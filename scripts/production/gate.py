#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Merge a checkpoint, run the complete gate, then push (and optionally promote).

The queue reservation and the test runner governor use separate configuration keys.
The governor starts a job when its expected memory fits and a CPU slot is free.
With no job running, the governor always starts one job.
Memory samples update the queue reservation and the recorded peaks.
A module above the governor's memory limit stops and runs again alone.
gate.conf sets the memory retry count. Each stop sends a message to the gate-alerts duty holder.
A job still running at the module time limit fails the gate (default 1800 s).
After the parallel pass, up to eight failed test modules run once more, alone.
A rerun names only the failed tests when each failure is inside a named test.
Time-limited jobs and the type check do not run again. Each test module uses a
builds.slice scope when its probe succeeds, unless disabled or already in that slice.
--tests-only runs the same suite runner without changing git refs or files.
Clean trees reuse full passes on the same host. Full test runs use all modules.
Targeted tests select affected modules from a certified ancestor. --nightly validates a shared clone.
SharedMachine is the default. WholeMachine uses one job per CPU without shared admission.
WholeMachine reruns failures for named or selected modules, or when the caller enables failure reruns.
Merge and tests-only runs omit type checks.
A daily --types-only run checks all scripts, including hooks.
A nightly type failure reports the checker output without requiring full test runs.
The daily service records a red type check on main and notifies the production owner.
The nightly run sends type diagnostics to the units that changed the code.
The user receives one result push if the daily failure stays unassigned past the assignment window.
A failure before the checks start sends the reason and the next run time.
Silence keeps each unassigned result and the newest not-run push.
Before the merge, the gate requires a Change-Review line on each incoming non-merge commit.
A commit that changes only Markdown or only tests can omit the line. After the
push, each visible change becomes a row in the change-review list that --change-review names, or
the production's top-level showrunner keeps (`change_review.list_path`), with the doc stamped into
its frontmatter; the first row creates a missing list, and the list commits itself in its vault.
The production is --production, else the calling showrunner's (its update timer); a gate that
finds neither is refused before the merge, so no merge lands without its rows.
"""
from __future__ import annotations

import sys

if __name__ == "__main__":
    sys.modules["scripts.production.gate"] = sys.modules[__name__]

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import deque
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, StrEnum, auto
import compileall
import fcntl
from functools import cache, partial
import hashlib
from importlib import import_module
import importlib.util
import json
import math
import os
from pathlib import Path
import py_compile
import re
from secrets import token_hex
import select
import shlex
import shutil
import signal
import stat
import statistics
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, BinaryIO, Literal, NoReturn, Protocol, TextIO, TypedDict, cast, override

from scripts.alerts import switch
from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, DailyLimitScope,
                                           OutsideDailyLimit, daily_limit_scope)
from scripts.lib import process_group, process_supervisor
from scripts.lib.process_start import Started, Unreadable, Zombie, process_start
from scripts.copies import caller_env
from scripts.herdr import pane_env
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import build_folders, cancellation, conf, file_lock, git_files, run_result, session_folder, waits
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.command_locks import COMMAND_LOCKS
from scripts.lib.copy_record import CopyError
from scripts.lib.waiting_rows import SETTINGS_PATHS, matching_worktree_entries, replay_settings_json
from scripts.lib.atomic_file import create_text_atomic, write_text_atomic
from scripts.lib.build_steps import (
    CLAIM_FAILURE_SUFFIX, TYPE_CHECK_BRANCH, gate_job_for_command, gate_job_from_process, gate_local_only_flag,
    read_step_names,
)
from scripts.message.session_send import notice_environment as notice_environment
from scripts.production import affected_modules  # noqa: E402
from scripts.production.gate_modules import (
    FAST_TRACK_IMPORTS, GateRefused, discover_test_modules, is_test_module, read_import_paths, test_module_name,
)
from scripts.production.gate_routes import (
    ALL_MODULES as ALL_MODULES, AllModules as AllModules, GatePlacementIncomplete, GateResultUnknown, GateTookNoRun,
    GateJobKind as GateJobKind, GateJobResult as GateJobResult, GateRun as GateRun, GuestGateBlocked,
    IMPORT_CHECK_JOB, ModuleCoverage, NoGateRecord, RecordSelection, SelectedModules as SelectedModules,
    SuiteMode as SuiteMode, TreeSelection as TreeSelection,
)
from scripts.production.affected_modules import (  # noqa: E402
    AffectedSelection, CertifiedBase, FullSuite, NoCertifiedBase, RecordsFresh, RecordsTooOld, SelectionRun,
    select_affected,
)
from scripts.lib.release_waiter import local_release_waiter  # noqa: E402
from scripts.buildlog import store  # noqa: E402
from scripts.buildlog.store import host_name  # noqa: E402
from scripts.lib.python_startup.runtime_test_proof import GATE_CONTAINER_PROOF_FD, GATE_PARENT_SOURCE_FD
from scripts.lib.testing_folders import PreparedTestRunsParent, private_roots, test_run_folder
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.lib.process_failure import failure_detail  # noqa: E402
from scripts.lib import scratch  # noqa: E402
from scripts.test_times import gate_record
from scripts.build_queue import admission_client, admission_records, admission_wire, placement  # noqa: E402
from scripts.build_queue.placement import MAC_LINUX_NO_ANSWER, MAC_LINUX_START_UNCONFIRMED
from scripts.build_queue import progress_profile
from scripts.build_queue.admission_client import (  # noqa: E402
    AdmissionHoldCheck, OuterReservation, cpu_pool_path, outer_reservation, step_identity,
)
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, FirstStepRefused, GateJobNotRecorded, StepJob

if TYPE_CHECKING:
    # Only some gate paths use these modules, so each such function imports them; tests that load gate skip the cost.
    from scripts.build_queue import first_step
    from scripts.build_queue.queue_place import QueuePlace
    from scripts.lib.test_container import ContainerLaunch
    from scripts.production import change_review, promotion, showrunners, staff

DEFAULT_MAX_RUNNING_JOBS = max(1, (os.cpu_count() or 2) // 2)
# The largest measured module was 0.52 GiB; this includes the 1.2 growth margin.
UNRECORDED_MODULE_RESERVATION_MIB = 640
# A module still running this long is killed and the run is red: a hung module holds every gate
# behind it. The slowest measured module took 387 s at load 152 (direct/test_verify_mac_offload.py,
# 2026-10-18); the limit is about 4.6 times that.
DEFAULT_MODULE_TIME_LIMIT_S = 1800
RELEASE_LOCK_WAIT_S = 60
# basedpyright resolves bpy with these Blender stubs.
# Later versions report diagnostics in bake_textures.py.
TYPECHECK_REQUIREMENTS = ("fake-bpy-module==20260822",)
# A types-only run selects no test module.
NO_TEST_MODULES = SelectedModules(())
NIGHTLY_TYPE_DIAGNOSTIC_LINES = 20
# Report a module when its runtime exceeds this factor and the floor above its recent median.
# On 2026-10-19, one module increased from 49 s to 1264 s without a report.
# Four tests each reached a 300 s timeout. System load alone changed runtime by about 2x.
# The median reports a repeated regression for about three runs before it becomes the baseline.
SLOW_MODULE_FACTOR = 3.0
SLOW_MODULE_FLOOR_S = 60.0
MODULE_HISTORY_RUNS = 5
# A failure inside a test has a Class.test row; an import failure is the class _FailedTest.
RERUN_TEST_NAME = re.compile(r"(?!_FailedTest\.)[A-Za-z_]\w*\.[A-Za-z_]\w*")
MEMORY_SAMPLE_SECONDS = 0.25
# Restore dispositions and the mask in every child, including types. The runner
# defers cancellation until the child is registered for cleanup.
SUITE_BOOTSTRAP = """import ctypes, os, signal, sys
if sys.platform == "linux":
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot set the gate parent death signal")
    if os.getppid() != int(os.environ["GATE_PARENT_PID"]):
        os.kill(os.getpid(), signal.SIGKILL)
for disposition in signal.valid_signals():
    if disposition not in (signal.SIGKILL, signal.SIGSTOP):
        signal.signal(disposition, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
os.execvp(sys.argv[1], sys.argv[1:])
"""


@dataclass
class GateArguments(argparse.Namespace):
    """Typed command-line boundary; merge fields are validated before use."""
    repo: str = field(default_factory=lambda: str(Path.cwd()))
    merge_branch: str = ""
    unit_branch: str = ""
    checkpoint: str = ""
    previous_checkpoint: str = ""
    change_review: str = ""
    production: str = ""
    unit: str = ""
    phase: str = ""
    body: str = "The full suite verified this checkpoint."
    promote: bool = False
    main_repo: str = "~/.claude"
    module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S
    affected: bool = False
    tests_only: bool = False
    promote_only: bool = False
    full: bool = False
    fail_fast: bool = False
    nightly: bool = False
    nightly_copy_commit: str | None = None
    types_only: bool = False
    nightly_report: bool = False
    modules: list[str] = field(default_factory=list)
    imports: tuple[str, ...] = ()
    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED
    enrolled: bool = False
    legacy_direct_main: bool = False
    command: tuple[str, ...] = ()
    prepared_copy: bool = False
    # nate's words for a run outside daily_limit_usd; empty for a run that the daily limit counts.
    daily_limit_words: str = ""


class NightlyChildState(Enum):
    NOT_STARTED = auto()
    STARTED = auto()
    OWNED = auto()


@dataclass
class NightlyChild:
    state: NightlyChildState = NightlyChildState.NOT_STARTED
    placement_failure: str = ""


_NIGHTLY_START_FD_ENV = "CLAUDE_NIGHTLY_START_FD"


@dataclass(frozen=True)
class SharedMachine:
    """Share the machine through admission, holds, memory limits, and CPU slots."""


@dataclass(frozen=True)
class HoldExemptNamedModuleMachine:
    """Share resources for a named run that the build hold exempts."""


@dataclass(frozen=True)
class BoxModuleMemoryStop:
    gib: float


class NoBoxModuleMemoryStop(Enum):
    DISABLED = auto()


def whole_machine_jobs(factor: float, cpus: int) -> int:
    return max(1, math.floor(factor * cpus))


def whole_machine_memory_mib() -> float:
    """Read live available memory. Without a reading, run one job at a time."""
    try:
        with cancellation.deferred_stops(), Path("/proc/meminfo").open(encoding="ascii") as source:
            for line in source:
                cancellation.check()
                fields = line.split()
                if len(fields) == 3 and fields[0] == "MemAvailable:" and fields[2] == "kB":
                    return int(fields[1]) / 1024
    except (OSError, ValueError):
        pass
    return 0.0


@dataclass(frozen=True, kw_only=True)
class GateSuiteRun(GateRun):
    """Keep the job limit that the runner used for this suite."""

    max_jobs: int


@dataclass(frozen=True)
class WholeMachine:
    """Use every CPU without shared admission or holds. Allow failure reruns for all modules when enabled."""
    module_seconds: dict[str, float] = field(default_factory=dict[str, float])
    module_progress: Callable[[str], None] | None = None
    rerun_failed_modules: bool = False
    report_pending_jobs: bool = False
    module_memory_stop: BoxModuleMemoryStop | NoBoxModuleMemoryStop = NoBoxModuleMemoryStop.DISABLED


@dataclass(frozen=True)
class GateBoxParent:
    """Use the AWS gate box's memory root, so its suites do not wait on the box disk."""

    path: Path


@dataclass(frozen=True)
class MacLinuxGuestGateParent:
    """Use the guest gate parent that Bubblewrap binds at the same path."""

    path: Path
    account_home: Path


class CheckoutTestRuns:
    """Use the test-runs parent of the checkout under test."""


CHECKOUT_TEST_RUNS = CheckoutTestRuns()
GateSuiteLocation = CheckoutTestRuns | GateBoxParent | MacLinuxGuestGateParent
SHARED_MACHINE = SharedMachine()


@dataclass(frozen=True)
class LocalGateAssignment:
    """Use the reservation that the queue granted to this gate."""

    grant: admission_wire.Admitted
    owner: placement.SubmittingOwner
    sidecar: Path

    def suite_place(self) -> QueuePlace:
        try:
            configuration = admission_records.read_memory_config()
        except conf.Unusable as error:
            raise GateRefused(str(error)) from error
        from scripts.build_queue.queue_place import HeldReservation, QueuePlace
        return QueuePlace(Path(self.grant.max_path).with_suffix(""), self.sidecar,
                          configuration=configuration, reservation=HeldReservation(self.grant))

    def mark_children(self, environment: dict[str, str]) -> None:
        directory = Path(self.grant.max_path).parent.resolve()
        socket_path = admission_wire.admission_socket_path().resolve()
        environment[admission_client.RESERVED_STEP_ENV] = (
            f"{self.grant.reservation}\t{self.owner.pid}\t{directory}\t{socket_path}\t{cpu_pool_path().resolve()}")


@dataclass(frozen=True)
class NoLocalGateGrant:
    """The suite runner has no gate grant from placement."""


NO_LOCAL_GATE_GRANT = NoLocalGateGrant()


@dataclass(frozen=True)
class NamedModules:
    """Run only the paths that the caller names for a diagnostic check."""
    paths: tuple[str, ...]


@dataclass(frozen=True)
class WholeModule:
    """Run every test of the module."""


WHOLE_MODULE = WholeModule()


@dataclass(frozen=True)
class FailedTests:
    """Run only the tests that failed in the module's first run, each named Class.test."""
    names: tuple[str, ...]


@dataclass(frozen=True)
class GateJobRequest:
    """A job to start, with its original path retained for holds and retries."""
    suite: str
    path: Path
    module: str
    kind: GateJobKind = GateJobKind.TEST_MODULE
    tests: WholeModule | FailedTests = WHOLE_MODULE


@dataclass
class RunningGateJob:
    suite: str
    path: Path
    process: subprocess.Popen[str]
    started: float
    started_at: float
    output: TextIO
    log: Path
    module: str
    # Set when the runner stops the job at its time or memory limit.
    killed_for: str = ""
    cpu_slot: SharedCPUSlot | NoSharedCPU = field(default_factory=lambda: NoSharedCPU())
    peak_memory_mib: float = 0.0
    kind: GateJobKind = GateJobKind.TEST_MODULE
    cpu_seconds: float = 0.0
    memory_stopped: bool = False
    folder_cleanup: ExitStack = field(default_factory=ExitStack)
    container: ContainerLaunch | None = None


@dataclass(frozen=True)
class TypeCheckGroup:
    folder: Path
    directories: tuple[str, ...]

    @property
    def types_key(self) -> str:
        return " ".join(self.directories)

    @property
    def module(self) -> str:
        return f"{gate_record.TYPE_CHECK_JOB[1]}/{self.folder.as_posix()}"


def type_check_groups(repo: Path, type_dirs: Sequence[str]) -> list[TypeCheckGroup]:
    """Group paths by their first folder under scripts."""
    scripts = Path("scripts")
    paths = {Path(name).relative_to(repo) if Path(name).is_absolute() and Path(name).is_relative_to(repo)
             else Path(name) for name in type_dirs}
    if scripts in paths:
        paths.remove(scripts)
        for child in (repo / scripts).iterdir():
            if (child.is_dir() and any(path.is_file() for path in child.rglob("*.py"))
                    or child.is_file() and child.suffix == ".py"):
                paths.add(child.relative_to(repo))
    groups: dict[Path, list[str]] = {}
    for path in sorted(paths):
        if any(parent in paths for parent in path.parents):
            continue
        folder = Path(*path.parts[:2]) if path.is_relative_to(scripts) else path
        groups.setdefault(folder, []).append(path.as_posix())
    return [TypeCheckGroup(folder, tuple(directories)) for folder, directories in sorted(groups.items())]


def whole_machine_type_budget_mib() -> float:
    """Read available memory before the first job. With no reading, run one group alone."""
    try:
        with Path("/proc/meminfo").open(encoding="ascii") as source:
            for line in source:
                match line.split():
                    case ["MemAvailable:", value, "kB"] if value.isdecimal():
                        return int(value) / 1024
                    case _:
                        continue
    except OSError:
        pass
    return 0.0


def type_group_order(repo: Path, groups: Mapping[str, TypeCheckGroup], timings: Mapping[str, float]) -> list[str]:
    """Start longer checks first. Order groups without times by Python source size."""
    suite, _ = gate_record.TYPE_CHECK_JOB

    def priority(module: str) -> tuple[bool, float]:
        key = f"{suite}/{module}"
        if key in timings:
            return False, -timings[key]
        size = 0
        for name in groups[module].directories:
            path = repo / name
            try:
                size += sum(file.stat().st_size for file in path.rglob("*.py")) if path.is_dir() else path.stat().st_size
            except OSError:
                continue
        return True, -size

    return sorted(groups, key=priority)


@dataclass(frozen=True)
class TypeCheckReservations:
    whole_mib: float
    groups_mib: Mapping[str, float]

    def admits(self, request: GateJobRequest, running: Sequence[RunningGateJob]) -> bool:
        if not running or not self.groups_mib:
            return True
        if request.kind is not GateJobKind.TYPE_CHECK and not any(job.kind is GateJobKind.TYPE_CHECK for job in running):
            return True

        def reservation(job: RunningGateJob | GateJobRequest) -> float:
            if job.kind is GateJobKind.TYPE_CHECK:
                return self.groups_mib[job.module]
            return UNRECORDED_MODULE_RESERVATION_MIB

        reserved = sum(max(job.peak_memory_mib, reservation(job)) for job in running)
        return reserved + reservation(request) <= self.whole_mib

    def next_index(self, pending: deque[GateJobRequest], running: Sequence[RunningGateJob]) -> int | None:
        """Start the longest group that fits, then consider the first test."""
        for index, job in enumerate(pending):
            if self.admits(job, running):
                return index
            if job.kind is not GateJobKind.TYPE_CHECK:
                break
        return None


class TypeOnlyReservations(TypeCheckReservations):
    """Limit type groups only. The shared memory governor controls test admission."""

    @override
    def admits(self, request: GateJobRequest, running: Sequence[RunningGateJob]) -> bool:
        if request.kind is not GateJobKind.TYPE_CHECK:
            return True
        active = [self.groups_mib[job.module] for job in running if job.kind is GateJobKind.TYPE_CHECK]
        return not active or sum(active) + self.groups_mib[request.module] <= self.whole_mib

    @override
    def next_index(self, pending: deque[GateJobRequest], running: Sequence[RunningGateJob]) -> int | None:
        """Let tests start while the next type group waits for memory."""
        if self.admits(pending[0], running):
            return 0
        return next((index for index, job in enumerate(pending) if job.kind is not GateJobKind.TYPE_CHECK), None)


def type_admission(machine: SharedMachine | HoldExemptNamedModuleMachine | ParentGateAssignment | WholeMachine,
                   queue_mib: float, groups_mib: Mapping[str, float]) -> TypeCheckReservations:
    if not isinstance(machine, WholeMachine):
        return TypeOnlyReservations(queue_mib, groups_mib)
    if not isinstance(machine.module_memory_stop, BoxModuleMemoryStop):
        # Without module samples, only the first group can start.
        return TypeOnlyReservations(0.0, groups_mib)
    return TypeCheckReservations(whole_machine_type_budget_mib() if groups_mib else 0.0, groups_mib)


@dataclass(frozen=True)
class RecordedJobPeaks:
    """Size module jobs from recorded peaks and use the calculated type reservation."""
    modules_mib: dict[str, float]
    types: TypeCheckReservations

    def reservation_mib(self, job: GateJobRequest) -> float:
        from scripts.build_queue.step_estimator import MEMORY_PEAK_MARGIN
        if job.kind is GateJobKind.TYPE_CHECK:
            return self.types.groups_mib[job.module]
        if not self.modules_mib:
            return float(UNRECORDED_MODULE_RESERVATION_MIB)
        peak_mib = self.modules_mib.get(f"{job.suite}/{job.module}")
        return (max(self.modules_mib.values()) if peak_mib is None else peak_mib) * MEMORY_PEAK_MARGIN


@dataclass
class SampledRSSAdmission:
    governor_mib: float
    latest_mib: float = 0.0
    job_memory_mib: dict[int, float] = field(default_factory=dict)
    reservations_mib: dict[int, float] = field(default_factory=dict)
    peak_mib: float = 0.0
    next_sample_at: float = 0.0

    def sample_due(self, now: float) -> bool:
        return now >= self.next_sample_at

    @property
    def reserved_mib(self) -> float:
        # A small startup sample does not release a running job's reservation.
        return sum(max(0.0, expected - self.job_memory_mib.get(pid, 0.0))
                   for pid, expected in self.reservations_mib.items())

    def observe(self, now: float, aggregate_mib: float, job_memory_mib: dict[int, float]) -> None:
        self.latest_mib = aggregate_mib
        self.peak_mib = max(self.peak_mib, aggregate_mib)
        self.job_memory_mib = job_memory_mib.copy()
        self.next_sample_at = now + MEMORY_SAMPLE_SECONDS

    def admits(self, expected_mib: float) -> bool:
        return not self.reservations_mib or self.latest_mib + self.reserved_mib + expected_mib <= self.governor_mib

    def reserve(self, pid: int, expected_mib: float) -> None:
        self.job_memory_mib[pid] = 0.0
        self.reservations_mib[pid] = expected_mib

    def release(self, pid: int) -> None:
        # Keep the last aggregate sample until the next scan; it may still
        # include this finished job, which conservatively delays admission.
        _ = self.job_memory_mib.pop(pid, 0.0)
        _ = self.reservations_mib.pop(pid, 0.0)


@dataclass(frozen=True)
class NoSharedCPU:
    pass


@dataclass(frozen=True)
class WaitingForCPU:
    pass


@dataclass
class SharedCPUSlot:
    descriptor: int
    token: bytes
    returned: bool = False

    def release(self) -> None:
        if not self.returned:
            with cancellation.defer_cleanup_signals():
                if os.write(self.descriptor, self.token) != 1:
                    raise GateRefused("could not return the shared CPU slot")
                self.returned = True
                recovery = ACTIVE_GATE_RECOVERY.get()
                if isinstance(recovery, GateRecovery):
                    recovery.tokens.remove(recovery.token(self.descriptor, self.token))
                    recovery.save()


@dataclass
class SharedCPUPool:
    descriptor: int
    blocking: int
    owned: list[SharedCPUSlot] = field(default_factory=list)
    deadline: float = math.inf

    def acquire(self) -> SharedCPUSlot:
        """Wait for a CPU slot or cancellation while no module runs."""
        started = time.monotonic()
        print("waits for a CPU slot", flush=True)
        try:
            with ExitStack() as cleanup:
                with cancellation.defer_cleanup_signals():
                    reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
                    _ = cleanup.callback(os.close, reader)
                    _ = cleanup.callback(os.close, writer)
                    previous = signal.set_wakeup_fd(writer)
                    _ = cleanup.callback(signal.set_wakeup_fd, previous)
                while True:
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("gate time limit while waiting for a CPU slot")
                    readable, _, _ = select.select([self.blocking, reader], [], [],
                                                    None if math.isinf(remaining) else remaining)
                    if reader in readable:
                        _ = os.read(reader, 4096)
                    if self.blocking in readable:
                        # Another gate can take the token after select returns.
                        with cancellation.defer_cleanup_signals():
                            slot = self.try_acquire()
                        if isinstance(slot, SharedCPUSlot):
                            return slot
        finally:
            print(f"CPU slot wait ended after {time.monotonic() - started:.3f} s", flush=True)

    def try_acquire(self) -> SharedCPUSlot | WaitingForCPU:
        with cancellation.defer_cleanup_signals():
            # CUSE devices need not honor O_NONBLOCK in the same way as pipes.
            if not select.select([self.descriptor], [], [], 0)[0]:
                return WaitingForCPU()
            try:
                token = os.read(self.descriptor, 1)
            except BlockingIOError:
                return WaitingForCPU()
            if not token:
                raise GateRefused("shared CPU pool returned no byte")
            slot = SharedCPUSlot(self.descriptor, token)
            self.owned.append(slot)
            recovery = ACTIVE_GATE_RECOVERY.get()
            if isinstance(recovery, GateRecovery):
                recovery.tokens.append(recovery.token(self.descriptor, token))
                recovery.save()
            return slot


@contextmanager
def shared_cpu_pool() -> Generator[SharedCPUPool | NoSharedCPU]:
    """Return owned slots before a standalone caller exits on SIGTERM."""
    with unwind_gate_on_sigterm(), _shared_cpu_pool() as pool:
        yield pool


@contextmanager
def _shared_cpu_pool() -> Generator[SharedCPUPool | NoSharedCPU]:
    path = cpu_pool_path()
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        yield NoSharedCPU()
        return
    except OSError as error:
        raise GateRefused(f"shared CPU pool {path}: {error}") from error
    try:
        mode = os.fstat(descriptor).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISCHR(mode)):
            raise GateRefused(f"shared CPU pool is not a FIFO or character device: {path}")
        blocking = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        pool = SharedCPUPool(descriptor, blocking)
        try:
            yield pool
        finally:
            with cancellation.defer_cleanup_signals():
                try:
                    for slot in pool.owned:
                        slot.release()
                finally:
                    os.close(blocking)
    finally:
        os.close(descriptor)


def gate_memory_limit_gib() -> float:
    """Read the memory limit of one test run, in GiB, when the gate uses it."""
    try:
        value = conf.read("build_admission").number("gate_memory_limit_gib")
    except conf.Unusable as error:
        raise GateRefused(str(error)) from error
    return value


# The Gate memory stop and Gate time limit rows on the Alerts page.
MEMORY_STOP_ALERT = 61
GATE_TIME_ALERT = 62


def tell_memory_stop(repo: Path, job: RunningGateJob, limit_gib: float,
                     mode: SuiteMode, rerun: bool) -> None:
    """Report each memory stop without changing the gate result on delivery failure."""
    from scripts.message import send_budget, session_send
    from scripts.production import duty_alert, staff

    if not switch.allowed(MEMORY_STOP_ALERT):
        return
    try:
        branch = checked_git(repo, "branch", "--show-current")
        checkpoint = checked_git(repo, "rev-parse", "--short", "HEAD")
        action = "runs again alone" if rerun else "the gate fails"
        text = (f"{mode.value} gate {branch} checkpoint {checkpoint}.\n"
                f"{job.suite}/{job.module} stopped at {job.peak_memory_mib / 1024:.3f} GiB; "
                f"limit {limit_gib:g} GiB; {action}.")
        recipient = duty_alert.recipient(staff.Duty.GATE_ALERTS)
        sent = subprocess.run(session_send.send_argv("--to", recipient.address, "--from", "gate", "--text", recipient.message(text), urgent=False),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              check=False, env=notice_environment(), timeout=send_budget.seconds())
        if sent.returncode:
            raise ValueError(failure_detail(sent))
    except Exception as error:
        print("Memory stop message could not be sent: " + " ".join(str(error).split()), flush=True)


class NoBuildHoldCheck:
    """Request admission while a build hold can be active."""


@contextmanager
def gate_reservation(repo: Path, temporary: Path, hold: BuildHoldWait | NoBuildHoldCheck, *,
                     type_dirs: Sequence[str] = (),
                     mode: SuiteMode = SuiteMode.GATE) -> Generator[QueuePlace]:
    from scripts.build_queue.queue_place import QueuePlaceRefused, no_hold_wait, queue_place
    if not temporary.is_dir():
        raise GateRefused(f"gate temporary directory is missing: {temporary}")
    try:
        program: str | Sequence[str] = (mode.value, "--type-dirs", *type_dirs) if type_dirs else mode.value
        before_check = (no_hold_wait if isinstance(hold, NoBuildHoldCheck)
                        else AdmissionHoldCheck(hold.wait_until_free, hold.admits))
        with queue_place(program, repo, before_check=before_check,
                         trace_sampling=admission_wire.ProcessTreeTraceSampling()) as place:
            yield place
    except QueuePlaceRefused as error:
        raise GateRefused(str(error)) from error


@dataclass
class BuildHoldWait:
    """Track admission and time spent waiting for another session's natedev hold."""
    seconds: float = field(default=0.0, init=False)
    waiting: bool = field(default=False, init=False)
    started: float = field(default=0.0, init=False)

    def admits(self) -> bool:
        from scripts.build_hold import build_hold
        try:
            directory = build_hold.holder_directory()
            holds = build_hold.home_holds(directory)
            # Load the hold check here to avoid the GPU routing import cycle.
            caller_waits_on_hold = cast(Callable[[build_hold.HomeHolds, Path], bool], getattr(
                import_module("scripts.build_targets.build_targets"), "caller_waits_on_hold"))
            held = caller_waits_on_hold(holds, directory)
        except (OSError, ValueError) as error:
            raise GateRefused(f"natedev hold state cannot be read: {error}") from error
        if held and not self.waiting:
            self.started = time.monotonic()
            self.waiting = True
            names = "; ".join(" ".join(holder.name.split()) for holder in holds.in_force)
            print(f"Gate hold: natedev is held by {names}; waiting for release", flush=True)
        elif not held and self.waiting:
            waited = time.monotonic() - self.started
            self.seconds += waited
            self.waiting = False
            print(f"Gate hold: released after {waited:.2f}s", flush=True)
        return not held

    def waited_s(self) -> float:
        """Include the current wait before it ends."""
        return self.seconds + (time.monotonic() - self.started if self.waiting else 0.0)

    def wait_until_free(self) -> None:
        from scripts.build_hold import build_hold
        if self.admits():
            return
        with local_release_waiter(build_hold.holder_directory(), build_hold.release_directory()) as events:
            while True:
                events.arm()
                if self.admits():
                    return
                events.wait(15.0)


def fetch_branches(repo: Path, *branches: str) -> None:
    _ = checked_git(repo, "fetch", "origin", *(f"+refs/heads/{branch}:refs/remotes/origin/{branch}" for branch in dict.fromkeys(branches)))


def command(arguments: Sequence[str], repo: Path) -> subprocess.CompletedProcess[str]:
    with ExitStack() as cleanup:
        recovery = ACTIVE_GATE_RECOVERY.get()
        process: subprocess.Popen[str] | None = None
        try:
            with cancellation.defer_cleanup_signals():
                process = cleanup.enter_context(subprocess.Popen(
                    arguments, cwd=repo, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, errors="replace", start_new_session=True, pass_fds=COMMAND_LOCKS.get()))
                if isinstance(recovery, GateRecovery):
                    recovery.add_group(process.pid)
            output, errors = process.communicate()
            return subprocess.CompletedProcess(arguments, cast(int, process.returncode), output, errors)
        except BaseException:
            if process is not None:
                try:
                    process_group.send_process_group(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _ = process.wait()
            raise
        finally:
            if isinstance(recovery, GateRecovery) and process is not None and process.returncode is not None:
                recovery.remove_group(process.pid)


def git(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return command(["git", *arguments], repo)


def checked_git(repo: Path, *arguments: str) -> str:
    result = git(repo, *arguments)
    if result.returncode:
        raise GateRefused(f"git {' '.join(arguments)}: {failure_detail(result)}")
    return result.stdout.strip()


class ReleaseLockState(Enum):
    ABSENT = auto()
    FREE = auto()
    HELD = auto()


def release_lock_state() -> ReleaseLockState:
    from scripts.build_hold import build_hold
    try:
        with (build_hold.release_directory() / "release.lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return ReleaseLockState.HELD
            fcntl.flock(lock, fcntl.LOCK_UN)
            return ReleaseLockState.FREE
    except FileNotFoundError:
        return ReleaseLockState.ABSENT
    except OSError as error:
        raise GateRefused(f"build-hold release lock cannot be read: {error}") from error


def wait_for_release_lock(wait_s: float = RELEASE_LOCK_WAIT_S, poll_interval_s: float = 0.2) -> None:
    deadline = time.monotonic() + wait_s
    while release_lock_state() is ReleaseLockState.HELD:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GateRefused(f"build-hold state stayed locked for {wait_s:g} s; main promotion refused")
        time.sleep(min(poll_interval_s, remaining))


def swapped_kib(pid: int) -> int:
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
        with cancellation.deferred_stops():
            for line in lines:
                cancellation.check()
                if line.startswith("VmSwap:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _children_by_scan() -> dict[int, set[int]]:
    """Map each process to its children from the parent field of every process on the host."""
    children: dict[int, set[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, set()).add(int(entry.name))
    return children


@cache
def _children_files_exist() -> bool:
    """Return true when the kernel has /proc/<pid>/task/<tid>/children files."""
    return Path(f"/proc/self/task/{threading.get_native_id()}/children").exists()


def _children_by_walk(roots: set[int]) -> dict[int, set[int]]:
    """Map each process under the roots to its children from the children file of each of its threads.

    The walk reads only the tree of the roots, not every process on the host.
    A process or thread that exits during the walk has no children.
    """
    children: dict[int, set[int]] = {}
    frontier = list(roots)
    while frontier:
        pid = frontier.pop()
        if pid in children:
            continue
        found: set[int] = set()
        try:
            tasks = os.listdir(f"/proc/{pid}/task")
        except OSError:
            tasks = []
        for task in tasks:
            try:
                found.update(int(child) for child in Path(f"/proc/{pid}/task/{task}/children").read_text().split())
            except (OSError, ValueError):
                continue
        children[pid] = found
        frontier.extend(found)
    return children


def process_tree(roots: set[int]) -> dict[int, set[int]]:
    """Return each root with all of its descendants.

    The tree comes from the children files; without them, from the parent field of every process.
    """
    children = _children_by_walk(roots) if _children_files_exist() else _children_by_scan()
    trees: dict[int, set[int]] = {}
    for root in roots:
        owned = {root}
        frontier = [root]
        while frontier:
            for child in children.get(frontier.pop(), ()):
                if child not in owned:
                    owned.add(child)
                    frontier.append(child)
        trees[root] = owned
    return trees


def resident_pages(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[21])
    except (OSError, ValueError, IndexError):
        return 0


def process_memory_mib(roots: set[int]) -> dict[int, float]:
    """Sum resident and swapped memory of our child roots and descendants, never other jobs.

    Swap counts: a job that leaks under memory pressure keeps its old pages swapped out, so its
    RSS alone stays low while it grows (2026-10-18: 10 GiB resident of 28 GiB held).
    """
    page_kib = os.sysconf("SC_PAGE_SIZE") / 1024
    pages: dict[int, int] = {}
    swapped: dict[int, int] = {}
    totals: dict[int, float] = {}
    for root, owned in process_tree(roots).items():
        for pid in owned - pages.keys():
            pages[pid] = resident_pages(pid)
            swapped[pid] = swapped_kib(pid)
        totals[root] = sum(pages[pid] * page_kib + swapped[pid] for pid in owned) / 1024
    return totals


def slower_than_recorded(seconds: float, recorded: float) -> bool:
    return seconds >= recorded * SLOW_MODULE_FACTOR and seconds - recorded >= SLOW_MODULE_FLOOR_S


def gate_state_dir() -> Path:
    from scripts.production import land_runs
    return land_runs.state_dir()


@dataclass(frozen=True)
class HeldGateToken:
    path: str
    device: int
    inode: int
    value: str


class RollbackRecoveryRefused(GateRefused):
    """The resources are free, but the checkout still needs rollback."""


def confirm_gate_groups_stopped(groups: set[int], *, deadline: float, sample_seconds: float) -> None:
    """Confirm that no live process remains in the stopped groups."""
    remaining: set[int] = set()
    for group in groups:
        try:
            process_group.send_process_group(group, 0)
        except ProcessLookupError:
            continue
        remaining.add(group)
    if not remaining:
        return
    if sys.platform != "linux":
        while (seconds := deadline - time.monotonic()) > 0:
            try:
                result = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="], capture_output=True,
                                        text=True, timeout=seconds, check=True)
            except (OSError, UnicodeError, subprocess.SubprocessError) as error:
                raise GateRefused(f"cannot read the process groups after SIGKILL: {error}") from error
            rows = [line.split() for line in result.stdout.splitlines()]
            if result.stderr or not rows or any(len(row) != 2 or not row[0].isdigit() for row in rows):
                raise GateRefused("cannot read the process groups after SIGKILL")
            if all(int(group) not in remaining or state.startswith(("Z", "X")) for group, state in rows):
                return
            time.sleep(max(0, min(sample_seconds, deadline - time.monotonic())))
        raise GateRefused("gate process groups did not stop after SIGKILL")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if int(fields[2]) not in remaining:
                continue
            descriptor = os.pidfd_open(int(entry.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
        try:
            if not select.select([descriptor], [], [], max(0, deadline - time.monotonic()))[0]:
                raise GateRefused(f"gate group member {entry.name} did not stop")
        finally:
            os.close(descriptor)


@dataclass
class GateRecovery:
    """Own the resources and merge baseline of one gate process."""
    path: Path
    repo: str
    pid: int
    start: str
    groups: dict[int, str] = field(default_factory=dict)
    folders: list[str] = field(default_factory=list)
    tokens: list[HeldGateToken] = field(default_factory=list)
    rollback: str = ""
    rollback_head: str = ""
    rollback_source: str = ""
    finished: bool = False
    container_scopes: dict[str, str] = field(default_factory=dict)

    def save(self) -> None:
        write_text_atomic(self.path, json.dumps({
            "repo": self.repo, "pid": self.pid, "start": self.start,
            "groups": self.groups, "folders": self.folders, "container_scopes": self.container_scopes,
            "tokens": [asdict(token) for token in self.tokens], "rollback": self.rollback,
            "rollback_head": self.rollback_head, "rollback_source": self.rollback_source,
            "finished": self.finished}) + "\n")

    def add_group(self, pid: int) -> None:
        identity = process_start(pid)
        if isinstance(identity, (Started, Zombie)):
            self.groups[pid] = identity.start
            self.save()

    def remove_group(self, pid: int) -> None:
        if pid in self.groups:
            del self.groups[pid]
            self.save()

    def token(self, descriptor: int, value: bytes) -> HeldGateToken:
        status = os.fstat(descriptor)
        return HeldGateToken(os.environ.get("BUILDLOG_JOBSERVER_FIFO", "/dev/steve"),
                             status.st_dev, status.st_ino, value.hex())

    def recover(self) -> None:
        """Stop recorded groups, return tokens, and undo the merge."""
        if self.finished:
            return
        config = admission_records.read_memory_config()
        scope_failures: list[str] = []
        if self.container_scopes:
            from scripts.lib.test_container import stop_scope

            for unit in tuple(self.container_scopes):
                try:
                    stop_scope(unit, config.program_stop_seconds)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    scope_failures.append(f"cannot stop module scope {unit}: {error}")
                    continue
                del self.container_scopes[unit]
                self.save()
        stopping: set[int] = set()
        for pid, start in self.groups.items():
            identity = process_start(pid)
            if isinstance(identity, Unreadable):
                raise GateRefused(f"cannot recover gate group {pid}: {identity.reason}")
            if isinstance(identity, (Started, Zombie)) and identity.start != start:
                continue
            try:
                process_group.send_process_group(pid, signal.SIGTERM)
                stopping.add(pid)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + config.program_stop_seconds
        for pid in stopping:
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                pass
            else:
                try:
                    _ = select.select([descriptor], [], [], max(0, deadline - time.monotonic()))
                finally:
                    os.close(descriptor)
            try:
                process_group.send_process_group(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        confirm_gate_groups_stopped(stopping, deadline=time.monotonic() + config.program_stop_seconds,
                                    sample_seconds=config.program_sample_seconds)
        self.groups.clear()
        self.save()
        while self.tokens:
            token = self.tokens[-1]
            with cancellation.defer_cleanup_signals():
                try:
                    descriptor = os.open(token.path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
                except FileNotFoundError:
                    descriptor = -1
                try:
                    return_to_fifo = False
                    if descriptor >= 0:
                        status = os.fstat(descriptor)
                        # The jobserver device reclaims tokens from a dead owner.
                        return_to_fifo = (stat.S_ISFIFO(status.st_mode)
                                          and (status.st_dev, status.st_ino) == (token.device, token.inode))
                    _ = self.tokens.pop()
                    # Publish the removal before the FIFO can receive the token.
                    self.save()
                    if return_to_fifo:
                        _ = os.write(descriptor, bytes.fromhex(token.value))
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
        for folder in self.folders:
            report_retained_gate_folder(folder, "the gate owner ended")
        if self.rollback:
            repo = Path(self.repo)
            try:
                with gate_operation_lock(repo) as descriptor, ExitStack() as cleanup:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        print(f"Recovered gate {self.pid}: rollback waits for the live gate in {repo}", flush=True)
                    else:
                        _ = cleanup.enter_context(scratch.copy_lock(repo))
                        rollback_merge(repo, self.rollback, checkpoint=self.rollback_source,
                                       recorded_merge=self.rollback_head, recovery=self)
                        self.rollback = ""
                        self.save()
            except (GateRefused, admission_records.CopyError, scratch.ScratchError, OSError, subprocess.SubprocessError) as error:
                if self.groups or self.tokens:
                    raise
                detail = f"gate recovery kept {self.path} for {repo}: {error}"
                if scope_failures:
                    raise GateRefused("\n".join((*scope_failures, detail))) from error
                raise RollbackRecoveryRefused(detail) from error
            if not self.rollback:
                print(f"Recovered gate {self.pid}: merge undone, not pushed", flush=True)
        if scope_failures:
            raise GateRefused("\n".join(scope_failures))
        if not self.rollback:
            self.finish()

    def finish(self) -> None:
        """Keep the recovery record when it names retained folders."""
        if self.folders:
            self.finished = True
            self.save()
        else:
            self.path.unlink(missing_ok=True)


def report_retained_gate_folder(folder: str, reason: str) -> None:
    print(f"kept for a manual removal list: {folder} (gate, {reason})", file=sys.stderr)


@dataclass(frozen=True)
class NoGateRecovery:
    """No gate owns resources in this calling context."""


NO_GATE_RECOVERY = NoGateRecovery()
ACTIVE_GATE_RECOVERY: ContextVar[GateRecovery | NoGateRecovery] = ContextVar(
    "active_gate_recovery", default=NO_GATE_RECOVERY)
_reported_foreign_gate_refusals: set[tuple[int, Path]] = set()


def gate_run_directory(repo: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(repo.resolve())).hexdigest()
    return gate_state_dir() / "active-runs" / identity


def recover_gate_runs(repo: Path) -> None:
    requested_checkout = str(repo.resolve())
    current = ACTIVE_GATE_RECOVERY.get()
    if isinstance(current, GateRecovery) and current.repo == requested_checkout and current.pid == os.getpid():
        return
    own_directory = gate_run_directory(repo)
    root = own_directory.parent
    if not root.exists():
        return
    refusals: list[str] = []
    for directory in sorted(root.iterdir()):
        if directory.is_dir():
            try:
                recover_gate_directory(directory, own_directory=own_directory)
            except RollbackRecoveryRefused as error:
                refusals.append(str(error))
    if refusals:
        raise RollbackRecoveryRefused("\n".join(refusals))


def recover_gate_directory(directory: Path, *, own_directory: Path) -> None:
    """Recover dead owners while holding the directory lock."""
    refusals: list[GateRefused] = []
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        for path in sorted(directory.glob("*.json")):
            try:
                recover_gate_record(path)
            except GateRefused as error:
                if directory == own_directory:
                    refusals.append(error)
                    continue
                report_key = (os.getpid(), path)
                if report_key not in _reported_foreign_gate_refusals:
                    reason = " ".join(str(error).splitlines())
                    print(f"Gate recovery kept {str(path)!r}: {reason}", file=sys.stderr)
                    _reported_foreign_gate_refusals.add(report_key)
    finally:
        os.close(descriptor)
    if refusals:
        message = "\n".join(str(error) for error in refusals)
        if all(isinstance(error, RollbackRecoveryRefused) for error in refusals):
            raise RollbackRecoveryRefused(message)
        raise GateRefused(message)


def recover_gate_record(path: Path) -> None:
    """Recover one record under its directory lock."""
    try:
        data = cast(dict[str, object], json.loads(path.read_text()))
    except FileNotFoundError:
        # The gate can remove its record while the scanner reads the directory.
        return
    if data.get("finished") is True:
        return
    pid, start = cast(int, data["pid"]), cast(str, data["start"])
    owner = process_start(pid)
    if isinstance(owner, Unreadable):
        raise GateRefused(f"cannot recover gate {pid}: {owner.reason}")
    if isinstance(owner, Started) and owner.start == start:
        return
    try:
        data = cast(dict[str, object], json.loads(path.read_text()))
    except FileNotFoundError:
        # The owner can finish cleanup before the process check detects its exit.
        return
    if data.get("finished") is True:
        return
    groups = cast(dict[str, str], data["groups"])
    tokens = [HeldGateToken(cast(str, token["path"]), cast(int, token["device"]),
                            cast(int, token["inode"]), cast(str, token["value"]))
              for token in cast(list[dict[str, object]], data["tokens"])]
    folders = [entry if isinstance(entry, str) else cast(dict[str, str], entry)["path"]
               for entry in cast(list[object], data["folders"])]
    recovery = GateRecovery(path, cast(str, data["repo"]), pid, start,
                            {int(group): identity for group, identity in groups.items()},
                            folders, tokens, cast(str, data["rollback"]),
                            cast(str, data["rollback_head"]), cast(str, data["rollback_source"]),
                            container_scopes=cast(dict[str, str], data.get("container_scopes", {})))
    active = ACTIVE_GATE_RECOVERY.set(recovery)
    try:
        recovery.recover()
    finally:
        ACTIVE_GATE_RECOVERY.reset(active)


@contextmanager
def gate_operation_lock(repo: Path) -> Generator[int]:
    """Keep one operation lock file for each checkout."""
    directory = gate_run_directory(repo)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "operation.lock"
    descriptor = file_lock.open_lock_descriptor(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        # A gate that execs wait.sh keeps this descriptor; the resumed gate adopts it.
        with file_lock.recorded(descriptor, path):
            yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def gate_recovery(repo: Path) -> Generator[GateRecovery]:
    current = ACTIVE_GATE_RECOVERY.get()
    if isinstance(current, GateRecovery) and current.repo == str(repo.resolve()) and current.pid == os.getpid():
        yield current
        return
    recover_gate_runs(repo)
    identity = process_start(os.getpid())
    if not isinstance(identity, Started):
        raise GateRefused("the gate has no readable process start")
    with gate_operation_lock(repo) as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        directory = gate_run_directory(repo)
        path = directory / f"{os.getpid()}-{token_hex(12)}.json"
        recovery = GateRecovery(path, str(repo.resolve()), os.getpid(), identity.start)
        token = ACTIVE_GATE_RECOVERY.set(recovery)
        try:
            with cancellation.defer_cleanup_signals():
                recovery.save()
            yield recovery
        finally:
            with cancellation.defer_cleanup_signals():
                ACTIVE_GATE_RECOVERY.reset(token)
                if not (recovery.groups or recovery.tokens or recovery.rollback or recovery.container_scopes):
                    recovery.finish()


@contextmanager
def private_gate_recovery(repo: Path, parent: Path) -> Generator[GateRecovery]:
    """Keep a whole-machine run's recovery files in its own temporary directory."""
    current = ACTIVE_GATE_RECOVERY.get()
    if isinstance(current, GateRecovery) and current.repo == str(repo.resolve()) and current.pid == os.getpid():
        yield current
        return
    identity = process_start(os.getpid())
    if not isinstance(identity, Started):
        raise GateRefused("the gate has no readable process start")
    request = build_folders.UniqueBuildFolder("gate-recovery-", build_folders.ExplicitBuildParent(parent))
    keep = False
    with build_folders.temporary_build_folder(request, keep_on_exit=lambda: keep) as directory:
        recovery = GateRecovery(directory / "run.json", str(repo.resolve()), os.getpid(), identity.start)
        recovery.save()
        token = ACTIVE_GATE_RECOVERY.set(recovery)
        try:
            yield recovery
        finally:
            ACTIVE_GATE_RECOVERY.reset(token)
            # Groups, tokens or a rollback keep the record for recovery; folders keep it for their report.
            pending = bool(recovery.groups or recovery.tokens or recovery.rollback or recovery.container_scopes)
            keep = pending or bool(recovery.folders)
            if recovery.folders and not pending:
                recovery.finish()


@contextmanager
def gate_temporary(recovery: GateRecovery, tool: str, parent: Path) -> Generator[Path]:
    request = build_folders.GateSuiteFolder(f"{tool}-", build_folders.ExplicitBuildParent(parent))
    with ExitStack() as cleanup:
        folder: Path | None = None
        try:
            with cancellation.defer_cleanup_signals():
                folder = cleanup.enter_context(build_folders.temporary_build_folder(
                    request, keep_on_exit=lambda: bool(recovery.container_scopes)))
                recovery.folders.append(str(folder))
                recovery.save()
                journal = _ACTIVE_GATE_FOLDER_JOURNAL.get()
                if journal is not None:
                    owner = request.owner
                    start: gate_record.GateFolderStart = {
                        "folder": str(folder), "pid": owner.pid, "sha": journal.sha,
                        "branch": journal.branch, "step": journal.step,
                    }
                    if isinstance(owner.start, Started):
                        start["process_start"] = owner.start.start
                    if isinstance(owner.boot, str):
                        start["boot_id"] = owner.boot
                    try:
                        start["folder"] = str(folder.resolve())
                    except (OSError, RuntimeError):
                        pass
                    journal.start = start
                    gate_record.write_gate_folder_event(start)
            yield folder
        finally:
            previous_signals = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            report_retention: Callable[[], None] | None = None
            try:
                try:
                    cleanup.close()
                finally:
                    if folder is not None:
                        try:
                            remaining = build_folders.temporary_allocation_entries(folder)
                        except OSError:
                            report_retention = partial(
                                report_retained_gate_folder, str(folder), "the gate could not confirm removal")
                        else:
                            if folder in remaining:
                                report_retention = partial(
                                    report_retained_gate_folder, str(folder), "the gate could not remove its folder")
                            elif remaining:
                                report_retention = partial(
                                    report_retained_gate_folder, ", ".join(map(str, remaining)),
                                    "the gate could not remove its lease files")
                            else:
                                recovery.folders.remove(str(folder))
                                recovery.save()
            finally:
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous_signals)
                if report_retention is not None:
                    report_retention()


def typecheck_venv_path() -> Path:
    return gate_state_dir() / "typecheck-venv"


def type_checker_requirement() -> str | None:
    """natedev's basedpyright as a pip requirement, so an AWS box type checks with the same version."""
    try:
        shown = subprocess.run([os.environ.get("GATE_BASEDPYRIGHT", "basedpyright"), "--version"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    version = re.match(r"basedpyright (\S+)\n", shown)
    return f"basedpyright=={version.group(1)}" if version else None


def install_type_checker(requirement: str) -> Path | str:
    """Install the type checker with uv. Return its launcher or the reason for failure.

    The wheel's node cannot start on NixOS. The launcher uses the target's node.
    """
    node, shell = shutil.which("node"), shutil.which("sh")
    if not node or not shell:
        return "node or sh is not on PATH"
    folder = gate_state_dir() / "type-checker"
    packages = folder / "packages"
    launcher = folder / "basedpyright"
    started = time.monotonic()
    try:
        # Refuse guest setup if the type check cannot read its heap setting.
        _ = conf.read("gate").whole("type_checker_heap_mib")
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        built = subprocess.run([os.environ.get("GATE_UV", "uv"), "pip", "install", "--no-deps", "--target",
                                str(packages), requirement],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
        if built.returncode:
            return failure_detail(built)
        # Real store paths, so the launcher needs no profile link inside the job sandbox.
        script = shlex.join([os.path.realpath(node), str(packages / "basedpyright" / "index.js")])
        _ = launcher.write_text(f'#!{os.path.realpath(shell)}\nexec {script} "$@"\n')
        launcher.chmod(0o755)
    except (conf.Unusable, OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    print(f"Type checker installed: {requirement} in {time.monotonic() - started:.1f} s", flush=True)
    return launcher


def box_type_dirs(requested: Sequence[str], checker: str) -> tuple[str, ...]:
    """Install the requested type checker on the AWS box and keep the type dirs; on a failure natedev runs the check."""
    if not requested or not checker:
        return ()
    installed = install_type_checker(checker)
    if isinstance(installed, str):
        print(f"Type checker not installed: {installed}. natedev runs the type check.", flush=True)
        return ()
    os.environ["GATE_BASEDPYRIGHT"] = str(installed)
    return tuple(requested)


def typecheck_python() -> Path | str:
    """The pinned type-check venv's interpreter, built with uv when absent; a failure is its reason."""
    venv = typecheck_venv_path()
    python = venv / "bin" / "python"
    stamp = venv / "gate-requirements.txt"
    wanted = "\n".join(TYPECHECK_REQUIREMENTS) + "\n"
    uv = os.environ.get("GATE_UV", "uv")
    command = f"{uv} venv --clear {venv} && {uv} pip install --python {python} {' '.join(TYPECHECK_REQUIREMENTS)}"
    venv.parent.mkdir(parents=True, exist_ok=True)
    with (venv.parent / "typecheck-venv.lock").open("w") as lock:
        # Gates run at the same time; one builds and the others wait for its stamp.
        fcntl.flock(lock, fcntl.LOCK_EX)
        if python.exists() and stamp.exists() and stamp.read_text() == wanted:
            return python
        stamp.unlink(missing_ok=True)
        with cancellation.deferred_stops():
            for argv in ([uv, "venv", "--clear", str(venv)],
                         [uv, "pip", "install", "--python", str(python), *TYPECHECK_REQUIREMENTS]):
                cancellation.check()
                try:
                    built = cancellation.interruptible(partial(
                        subprocess.run, argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600))
                except (OSError, subprocess.TimeoutExpired) as error:
                    return f"type-check venv missing: {error}; build it with: {command}"
                if built.returncode:
                    return f"type-check venv missing: {failure_detail(built)}; build it with: {command}"
        _ = stamp.write_text(wanted)
        print(f"Type-check venv built: {venv}", flush=True)
        return python


def read_history(path: Path) -> dict[str, list[float]]:
    try:
        value = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: [float(seconds) for seconds in cast(list[object], runs)
                  if isinstance(seconds, (int, float)) and seconds >= 0]
            for key, runs in cast(dict[object, object], value).items()
            if isinstance(key, str) and isinstance(runs, list)}


def save_measures(path: Path, measures: dict[str, float] | dict[str, list[float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            _ = output.write(json.dumps(measures, sort_keys=True) + "\n")
            output.close()
            _ = temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def container_module_folder(recovery: GateRecovery, request: build_folders.BuildFolderSpec) -> Generator[Path]:
    root: Path | None = None
    with build_folders.temporary_build_folder(
            request, keep_on_exit=lambda: str(root) in recovery.container_scopes.values()) as root:
        yield root


def reap_gate_job(job: RunningGateJob, *, block: bool = False) -> None:
    """Collect the leader's status and CPU once, including children it waited for."""
    if job.process.returncode is not None:
        return
    with cancellation.defer_cleanup_signals():
        pid, status, usage = os.wait4(job.process.pid, 0 if block else os.WNOHANG)
        if pid:
            job.process.returncode = os.waitstatus_to_exitcode(status)
            job.cpu_seconds = usage.ru_utime + usage.ru_stime


def signal_gate_group(group: int, number: signal.Signals) -> None:
    try:
        process_group.send_process_group(group, number)
    except ProcessLookupError:
        pass


def reap_stopped_gate_jobs(jobs: Sequence[RunningGateJob]) -> None:
    if not jobs:
        return
    config = admission_records.read_memory_config()
    deadline = time.monotonic() + config.program_stop_seconds
    while True:
        for job in jobs:
            reap_gate_job(job)
        if all(job.process.returncode is not None for job in jobs):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GateRefused("gate module leaders did not stop after SIGKILL")
        time.sleep(min(config.program_sample_seconds, remaining))
    scope_errors: list[str] = []
    for job in jobs:
        if job.container is not None:
            try:
                job.container.finish(config.program_stop_seconds)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                scope_errors.append(f"cannot stop module scope {job.container.unit}: {error}")
    if scope_errors:
        raise GateRefused("\n".join(scope_errors))
    confirm_gate_groups_stopped({job.process.pid for job in jobs},
                                deadline=time.monotonic() + config.program_stop_seconds,
                                sample_seconds=config.program_sample_seconds)
    recovery = ACTIVE_GATE_RECOVERY.get()
    if isinstance(recovery, GateRecovery):
        for job in jobs:
            if job.container is not None:
                _ = recovery.container_scopes.pop(job.container.unit, None)
                recovery.save()
            recovery.remove_group(job.process.pid)


def kill_job_group(job: RunningGateJob) -> None:
    # A module can leave children after its leader exits.
    signal_gate_group(job.process.pid, signal.SIGKILL)
    reap_stopped_gate_jobs([job])


def stop_gate_jobs(jobs: Sequence[RunningGateJob]) -> None:
    """Stop all groups, reap their leaders, and check for live members."""
    config = admission_records.read_memory_config()
    deadline = time.monotonic() + config.program_stop_seconds
    for job in jobs:
        if job.container is not None:
            job.container.terminate()
        else:
            signal_gate_group(job.process.pid, signal.SIGTERM)
    while True:
        for job in jobs:
            reap_gate_job(job)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or all(job.process.returncode is not None for job in jobs):
            break
        time.sleep(min(config.program_sample_seconds, remaining))
    for job in jobs:
        signal_gate_group(job.process.pid, signal.SIGKILL)
    reap_stopped_gate_jobs(jobs)


def used_reads_due() -> bool:
    """Read the report index: an AWS merge gate records used reads until the first green one of the day."""
    from scripts.buildlog import index

    day_start = datetime.now(user_zone()).replace(hour=0, minute=0, second=0, microsecond=0)
    with index.gate_history_reader() as connection:
        return gate_record.used_reads_due(connection, day_start)


def failure_log_tail(output: str) -> str:
    """Keep the same output limit as the saved failure log."""
    limit = conf.read("test_times").whole("gate_failure_log_kib") * 1024
    return output.encode("utf-8")[-limit:].decode("utf-8", errors="replace")


def indent_module_output(output: str) -> str:
    """Keep every line of module output below the gate heading."""
    return "".join("  " + line for line in output.splitlines(keepends=True))


def stop_at_time_limit(running: Sequence[RunningGateJob], failed: Sequence[GateJobResult],
                       began: float, deadline: float) -> str:
    """Stop our groups and retain the names and tracebacks for the owner."""
    elapsed = time.monotonic() - began
    if began + elapsed < deadline:
        return ""
    limit = deadline - began
    names = ", ".join(f"{job.suite}/{job.module}" for job in running) or "(none)"
    report = f"time limit: limit {limit:g} s; elapsed {elapsed:.3f} s; running modules: {names}"
    for job in running:
        job.killed_for = report
    stop_gate_jobs(running)
    details = [f"--- {job.suite}/{job.module} exit={job.returncode} ---\n"
               + indent_module_output(failure_log_tail(job.output))
               for job in failed if job.returncode]
    details.extend(f"--- {job.suite}/{job.module} stopped ---\n"
                   + indent_module_output(failure_log_tail(job.log.read_text(errors="replace")))
                   for job in running)
    full_report = "\n".join([report, *details])
    print(full_report, flush=True)
    return full_report


def one_minute_load() -> float:
    return os.getloadavg()[0]


def module_order(modules: Sequence[tuple[str, Path]], timings: dict[str, float],
                 repo: Path) -> list[tuple[str, Path]]:
    """`modules` in start order: modules with no recorded time first, then the slowest recorded first."""
    return sorted(modules, key=lambda item: (f"{item[0]}/{test_module_name(repo, *item)}" in timings,
                                             -timings.get(f"{item[0]}/{test_module_name(repo, *item)}", 0)))


@cache
def _gate_program_source(_pid: int) -> BinaryIO:
    """Keep a source descriptor for this process, including after a fork."""
    return Path(__file__).resolve().open("rb")


# The placement belongs to this gate. A test child can run gate code, so it must not read the placement.
_GATE_PLACEMENT_VARIABLES = caller_env.CALLER_PLACEMENT_VARIABLES


def gate_child_environment(environment: Mapping[str, str], descriptors: tuple[int, ...], *,
                           kind: GateJobKind = GateJobKind.TEST_MODULE) -> tuple[dict[str, str], tuple[int, ...]]:
    """Return the child environment and its descriptors.

    Remove the gate placement and filter descriptor variables against the passed descriptors.
    Add the gate source descriptor for a Linux test module.
    """
    passed_leases = {str(descriptor) for descriptor in descriptors}
    job_environment: dict[str, str] = {}
    for name, value in environment.items():
        if name in ("LISTEN_FDS", GATE_PARENT_SOURCE_FD, GATE_CONTAINER_PROOF_FD, *_GATE_PLACEMENT_VARIABLES):
            continue
        if name.endswith("_FDS"):
            value = ",".join(number for number in value.split(",") if number in passed_leases)
            if not value:
                continue
        elif (name.endswith("_FD") or "_FD_" in name) and value not in passed_leases:
            continue
        job_environment[name] = value
    job_environment["GATE_PARENT_PID"] = str(os.getpid())
    if sys.platform == "linux" and kind is GateJobKind.TEST_MODULE:
        source = _gate_program_source(os.getpid()).fileno()
        job_environment[GATE_PARENT_SOURCE_FD] = str(source)
        descriptors = (*descriptors, source)
    return job_environment, descriptors


def start_gate_job(suite: str, path: Path, argv: Sequence[str], repo: Path,
                   environment: dict[str, str], log: Path, *,
                   kind: GateJobKind = GateJobKind.TEST_MODULE, container: bool = False) -> RunningGateJob:
    module = test_module_name(repo, suite, path)
    with ExitStack() as launch:
        output = log.open("w+")
        started = time.monotonic()
        started_at = time.time()
        try:
            with cancellation.defer_cleanup_signals():
                job_environment, descriptors = gate_child_environment(environment, COMMAND_LOCKS.get(), kind=kind)
                prepared = None
                recovery = ACTIVE_GATE_RECOVERY.get()
                if container and kind is GateJobKind.TEST_MODULE:
                    from scripts.lib.test_container import ContainerLaunch

                    try:
                        prepared = ContainerLaunch(argv, repo, log.parent, job_environment, descriptors, launch)
                    except ValueError as error:
                        raise GateRefused(str(error)) from error
                    argv, job_environment, descriptors = prepared.argv, prepared.environment, prepared.descriptors
                    if isinstance(recovery, GateRecovery):
                        recovery.container_scopes[prepared.unit] = str(log.parent)
                        recovery.save()
                try:
                    process = subprocess.Popen([str(python_shim(repo)), "-c", SUITE_BOOTSTRAP, *argv],
                                               cwd=repo, env=job_environment,
                                               stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, text=True,
                                               start_new_session=True, pass_fds=descriptors)
                except BaseException:
                    if prepared is not None and isinstance(recovery, GateRecovery):
                        del recovery.container_scopes[prepared.unit]
                        recovery.save()
                    raise
                job = RunningGateJob(suite, path, process, started, started_at, output, log, module, kind=kind,
                                     container=prepared)
                try:
                    if isinstance(recovery, GateRecovery):
                        recovery.add_group(process.pid)
                    if prepared is not None:
                        prepared.confirm(process.pid, _gate_program_source(os.getpid()).fileno())
                except BaseException:
                    kill_job_group(job)
                    raise
        except BaseException:
            output.close()
            raise
    return job


GATE_MODULE_OWNER = "gate module"
GUEST_GATE_PARENT_PID = "GATE_GUEST_PARENT_PID"
_MODULE_CALLER_VARIABLES = frozenset({
    *caller_env.CALLER_ROUTE_VARIABLES, "BUILDLOG_NIGHTLY_REPLACES",
    pane_env.CODE_MODE_ENV, pane_env.BERTH_SESSION_ENV, session_folder.FOLDER_ENV,
    "BASH_ENV", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_NAME", "CLAUDE_ENV_FILE",
    "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID",
    "HERDR_AGENT_PANE", "HERDR_ENV", "HERDR_PANE_ID", "HERDR_SESSION", "HERDR_SOCKET_PATH",
    "HERDR_TAB_ID", "HERDR_WORKSPACE_ID", "TMUX", "TMUX_PANE", "TMP", "TEMP",
})
# One process imports each test module, so its bytecode file gives no gain.
_TEST_MODULE_PATH = re.compile(r"(^|/)test_[^/]*[.]py$")
# Flags 3 mark a bytecode file that checks the hash of its source at each import.
_CHECKED_HASH_FLAGS = 3


def _bytecode_is_current(source: str) -> bool:
    """Return true when the bytecode file of a source checks the hash of that source and the hash matches."""
    try:
        with open(importlib.util.cache_from_source(source), "rb") as compiled:
            header = compiled.read(16)
        source_hash = importlib.util.source_hash(Path(source).read_bytes())
    except OSError:
        return False
    return header == importlib.util.MAGIC_NUMBER + _CHECKED_HASH_FLAGS.to_bytes(4, "little") + source_hash


class _SkipTestsAndCurrent:
    """Tell compileall to skip a test module and a source whose bytecode file is current.

    Without force, compileall skips only a source whose file has the timestamp form.
    A hash-checked file never has that form, so without this check each call compiles each source again.
    The gate passes force, so this check is the only skip, and a timestamp file is compiled again.
    """

    def search(self, path: str) -> bool:
        return _TEST_MODULE_PATH.search(path) is not None or (path.endswith(".py") and _bytecode_is_current(path))


def compile_bytecode(repo: Path) -> None:
    """Compile the modules of the checkout one time into the __pycache__ folders beside them.

    Test processes write no bytecode. Without these files, each process compiles each module that it imports.
    The files are in place, so isolated (-I) children and paths through '..' also read them.
    No bytecode prefix is set, so children read the compiled standard library of the interpreter.
    The gate interpreter runs each module, so the files match its cache tag.
    Each file checks the hash of its source at import, so a changed source compiles again.
    A source whose file is current keeps that file, so a second call compiles only the changed sources.
    A file that does not compile stays out, and its import reports the error.
    A Git checkout that does not ignore __pycache__ gets no files, so the gate sees no change to its tree.
    Without a git command, the folder gets no files, because no check can prove that Git ignores them.
    """
    probe = f"scripts/__pycache__/probe.{sys.implementation.cache_tag}.pyc"
    try:
        ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--no-index", probe],
                                 stdin=subprocess.DEVNULL, capture_output=True, check=False)
    except FileNotFoundError:
        return
    if ignored.returncode == 1:
        return
    previous = sys.pycache_prefix
    sys.pycache_prefix = None
    try:
        _ = compileall.compile_dir(repo / "scripts", force=True, quiet=2, rx=_SkipTestsAndCurrent(),
                                   invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
    finally:
        sys.pycache_prefix = previous


def test_module_environment(root: Path, environment: dict[str, str]) -> dict[str, str]:
    """Use private roots and remove the caller's launch variables.

    Set tripwires for build tools and live memory.
    """
    root = root.absolute()
    buildlog = root / "buildlog"
    buildlog.mkdir()
    tools = root / "build-tool-tripwires"
    tools.mkdir()
    marker = root / "build-tool-calls.jsonl"
    script = f"""#!/usr/bin/env {Path(__file__).resolve().parents[1] / "lib/py"}
import fcntl, json, sys
with open({str(marker)!r}, "a") as output:
    fcntl.flock(output, fcntl.LOCK_EX)
    output.write(json.dumps(sys.argv) + "\\n")
raise SystemExit(99)
"""
    for name in ("cargo", "rustc", "rustdoc", "rustup", "cargo-nextest"):
        executable = tools / name
        _ = executable.write_text(script)
        executable.chmod(0o755)
    cargo = str(root / "target")
    inherited = {name: value for name, value in environment.items() if name not in _MODULE_CALLER_VARIABLES}
    # Keep an explicit queue owner. Otherwise, name the module as the owner of its requests.
    owner = admission_records.named_owner(inherited, GATE_MODULE_OWNER)
    roots = private_roots(root)
    return {**inherited, **owner, "PYTHONDONTWRITEBYTECODE": "1",
            build_folders.GATE_MODULE_FOLDER_ENV: str(root),
            "CARGO_TARGET_DIR": cargo, "CARGO_BUILD_BUILD_DIR": cargo,
            "HERDR_BIN": MISSING_HERDR_BIN,
            "STAFF_FILE": str(root / "staff.json"),
            build_folders.GATE_MODULE_TEMP_DIR: roots[build_folders.TEST_RUN_FOLDER_ENV],
            "HERDR_PANE_RECORD_DIR": str(root / "herdr-panes"),
            "BUILDLOG_DIR": str(buildlog),
            **roots,
            "TEST_TIMES_OUT": str(root / "test-times.json"),
            "BUILDLOG_LIVE_MEMORY_TRIPWIRE": str(root / "live-memory-reads.jsonl"),
            "PATH": str(tools) + os.pathsep + environment.get("PATH", os.defpath)}


def finish_gate_job(job: RunningGateJob, status: int) -> GateJobResult:
    seconds = time.monotonic() - job.started
    kill_job_group(job)
    job.output.close()
    captured = job.log.read_text(errors="replace")
    marker = job.log.parent / "build-tool-calls.jsonl"
    calls = [cast(list[str], json.loads(line)) for line in marker.read_text().splitlines()] if marker.exists() else []
    for call in calls:
        captured += f"\n{job.module}: a test started real {Path(call[0]).name}: {shlex.join(call[1:])}\n"
    memory_marker = job.log.parent / "live-memory-reads.jsonl"
    readings = memory_marker.read_text(errors="replace").splitlines() if memory_marker.exists() else []
    for line in readings:
        try:
            decoded = cast(object, json.loads(line))
            if not isinstance(decoded, dict):
                raise ValueError("record must be an object")
            reading = cast(dict[str, object], decoded)
            path, argv, pid = reading.get("reading"), reading.get("argv"), reading.get("pid")
            if (not isinstance(path, str) or not isinstance(argv, list) or type(pid) is not int
                    or not all(isinstance(arg, str) for arg in cast(list[object], argv))):
                raise ValueError("record fields are invalid")
            detail = f"{path}: {shlex.join(cast(list[str], argv))}"
        except ValueError:
            detail = f"(unreadable record): {line}"
        captured += f"\n{job.module}: a test read live memory {detail}\n"
    config_marker = job.log.parent / "live-config-writes"
    config_violation = config_marker.is_file()
    if config_violation:
        path = config_marker.read_text(encoding="utf-8", errors="replace").partition("\n")[0]
        captured += f"\n{job.module}: a test attempted to write live configuration at {path or '(path unavailable)'}\n"
    times = (gate_record.TimingNotApplicable() if job.kind is not GateJobKind.TEST_MODULE
             else gate_record.read_module_times(job.log.parent / "test-times.json"))
    job.folder_cleanup.close()
    if job.killed_for:
        captured = f"{job.killed_for}\n{captured}"
    # Python 3.13 returns 5 for empty helper modules; import errors still return 1.
    if (job.kind is GateJobKind.TEST_MODULE and status == 5
            and re.search(r"^Ran 0 tests in", captured, re.MULTILINE) and "NO TESTS RAN" in captured):
        status = 0
    if job.kind is GateJobKind.TYPE_CHECK:
        status = 0 if status == 0 and re.search(r"^0 errors, 0 warnings, 0 notes\s*$", captured, re.MULTILINE) else 1
    if (job.memory_stopped or job.killed_for.startswith("time limit")) and status == 0:
        status = 1
    tripwire_tripped = bool(calls or readings or config_violation)
    if tripwire_tripped:
        status = 1
    return GateJobResult(job.suite, job.module, status, seconds, captured, job.killed_for,
                         tripwire_tripped, job.kind, job.cpu_seconds, times, job.peak_memory_mib,
                         memory_stopped=job.memory_stopped,
                         wall_clock=gate_record.WallClockSpan(job.started_at, time.time()))


def joined_type_results(results: Sequence[GateJobResult]) -> list[GateJobResult]:
    """Keep one type-check verdict and print each output line once."""
    suite, module = gate_record.TYPE_CHECK_JOB
    groups = sorted((job for job in results if job.kind is GateJobKind.TYPE_CHECK and job.module != module),
                    key=lambda job: (bool(job.returncode), job.module))
    if not groups:
        return list(results)
    failed = [job for job in groups if job.returncode]
    spans = [job.wall_clock for job in groups if isinstance(job.wall_clock, gate_record.WallClockSpan)]
    span = (gate_record.WallClockSpan(min(item.started_at for item in spans), max(item.ended_at for item in spans))
            if spans else gate_record.WallClockNotRecorded("no type group started"))
    joined = GateJobResult(
        suite, module, failed[0].returncode if failed else 0,
        span.ended_at - span.started_at if isinstance(span, gate_record.WallClockSpan) else 0.0,
        "\n".join(dict.fromkeys(line for job in groups for line in job.output.splitlines())),
        next((job.killed_for for job in groups if job.killed_for), ""),
        any(job.tripwire_tripped for job in groups), GateJobKind.TYPE_CHECK,
        sum(job.cpu_seconds for job in groups), gate_record.TimingNotApplicable(),
        max(job.peak_mib for job in groups), wall_clock=span)
    return [job for job in results if job.kind is not GateJobKind.TYPE_CHECK] + [joined]


def rerun_scope(result: GateJobResult) -> WholeModule | FailedTests:
    """Rerun only the failed tests when each failure is inside a named test, else the whole module."""
    if isinstance(result.times, (gate_record.NoModuleTimes, gate_record.TimingNotApplicable)):
        return WHOLE_MODULE
    names = tuple(test["test"] for test in result.times["tests"] if test["status"] in gate_record.FAILED_STATUSES)
    if not names or not all(RERUN_TEST_NAME.fullmatch(name) for name in names):
        return WHOLE_MODULE
    return FailedTests(names)


@dataclass(frozen=True)
class CleanTestTree:
    tree: str
    commit: str
    branch: str


@dataclass(frozen=True)
class UnrecordableTestTree:
    reason: str
    dirty_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class NoPendingTestPass:
    """The routed gate has no local pass to publish."""


@dataclass
class RoutedGateTree:
    repo: Path
    tree: str
    pending_pass: PendingTestPass | NoPendingTestPass = NoPendingTestPass()


@dataclass(frozen=True)
class NoRoutedGateTree:
    """The caller did not bind the gate to a tree."""


ACTIVE_ROUTED_GATE_TREE: ContextVar[RoutedGateTree | NoRoutedGateTree] = ContextVar(
    "routed_gate_tree", default=NoRoutedGateTree())


def routed_gate_tree(repo: Path) -> RoutedGateTree | NoRoutedGateTree:
    routed = ACTIVE_ROUTED_GATE_TREE.get()
    return routed if isinstance(routed, RoutedGateTree) and routed.repo == repo else NoRoutedGateTree()


def matches_routed_gate_tree(repo: Path, tree: str) -> bool:
    routed = routed_gate_tree(repo)
    return isinstance(routed, NoRoutedGateTree) or routed.tree == tree


def read_gate_checkout(cloud: AssignedCloudGateRoute, repo: Path) -> tuple[str, set[str]]:
    try:
        return cloud.working_tree(repo)
    except (affected_modules.GraphError, OSError, ValueError, subprocess.CalledProcessError) as error:
        raise GateRefused(str(error)) from error


def clean_test_tree(repo: Path) -> CleanTestTree | UnrecordableTestTree:
    try:
        paths = sorted(affected_modules.dirty_paths(repo))
    except affected_modules.GraphError as error:
        raise GateRefused(str(error)) from error
    if paths:
        return UnrecordableTestTree("checkout is dirty", tuple(paths))
    return head_test_tree(repo)


def head_test_tree(repo: Path) -> CleanTestTree:
    ref = checked_git(repo, "rev-parse", "--symbolic-full-name", "HEAD")
    commit, tree = checked_git(repo, "show", "-s", "--no-show-signature", "--format=%H%n%T", ref).splitlines()
    return CleanTestTree(tree, commit, ref.removeprefix("refs/heads/"))


@dataclass(frozen=True)
class NoFullRunRequired:
    pass


NO_FULL_RUN_REQUIRED = NoFullRunRequired()


@dataclass(frozen=True)
class ValidatedTestPass:
    tree: CleanTestTree
    selection: AffectedSelection | FullSuite
    required: FullSuite | NoFullRunRequired


@dataclass
class PassedTreeLedger:
    repo: Path
    source: Literal["tests-only", "checkpoint"]
    tree: CleanTestTree | UnrecordableTestTree
    suites: list[str]
    unavailable: bool = False

    @property
    def path(self) -> Path:
        from scripts.production import land_runs
        selected = os.environ.get("GATE_PASSED_DIR")
        directory = land_runs.default_state_dir() if selected is None else Path(selected).expanduser()
        return directory / "passed-trees.jsonl"

    def report_error(self, error: Exception) -> None:
        if not self.unavailable:
            print(f"Test pass ledger unavailable; tests cannot be reused or recorded: {str(error).replace(chr(10), '; ')}", flush=True)
        self.unavailable = True

    def records(self) -> list[dict[str, object]]:
        if self.unavailable:
            return []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Both operations require append access; unavailable certification runs
        # all modules and cannot silently reuse a record it cannot extend.
        with self.path.open("a+", encoding="utf-8") as ledger:
            _ = ledger.seek(0)
            records: list[dict[str, object]] = []
            for line in ledger:
                value = cast(object, json.loads(line))
                if not isinstance(value, dict):
                    raise ValueError("invalid test pass record")
                record = cast(dict[str, object], value)
                if (not all(isinstance(record.get(key), str) for key in
                            ("tree", "commit", "at", "host", "checkout", "source"))
                        or not isinstance(record.get("suites"), list)
                        or not all(isinstance(name, str) for name in cast(list[object], record["suites"]))
                        or record["source"] not in ("tests-only", "checkpoint")
                        or record.get("kind", "full") not in ("full", "affected")):
                    raise ValueError("invalid test pass fields")
                at = datetime.fromisoformat(cast(str, record["at"]))
                if at.tzinfo is None:
                    raise ValueError("test pass time has no zone")
                records.append(record)
        return records

    def reuse(self, *, report: bool = True) -> bool:
        if isinstance(self.tree, UnrecordableTestTree) or not matches_routed_gate_tree(self.repo, self.tree.tree):
            return False
        try:
            records = reversed(self.records())
            with cancellation.deferred_stops():
                for record in records:
                    cancellation.check()
                    if (record.get("kind", "full") == "full"
                            and record["tree"] == self.tree.tree and record["host"] == host_name()
                            and record["suites"] == self.suites):
                        if report:
                            at = datetime.fromisoformat(cast(str, record["at"]))
                            when = at.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M:%S %Z")
                            print(f"tests reused from {self.tree.tree[:12]} ({when}, {record['source']}, {record['checkout']})", flush=True)
                        return True
        except (OSError, ValueError) as error:
            self.report_error(error)
        return False

    def certified_base(self) -> CertifiedBase | NoCertifiedBase:
        try:
            records = sorted(self.records(), key=lambda record: datetime.fromisoformat(cast(str, record["at"])), reverse=True)
            with cancellation.deferred_stops():
                for record in records:
                    cancellation.check()
                    if (record.get("kind", "full") != "full" or record["host"] != host_name()
                            or record["suites"] != self.suites):
                        continue
                    commit = cast(str, record["commit"])
                    ancestry = cancellation.interruptible(partial(git, self.repo, "merge-base", "--is-ancestor", commit, "HEAD"))
                    if not ancestry.returncode:
                        return CertifiedBase(commit, cast(str, record["at"]))
        except (OSError, ValueError) as error:
            self.report_error(error)
        return NoCertifiedBase()

    def record_pass(self, selection: AffectedSelection | FullSuite, *,
                    discovered: Sequence[tuple[str, Path]] = (),
                    required: FullSuite | NoFullRunRequired = NO_FULL_RUN_REQUIRED) -> None:
        PendingTestPass(self, selection, discovered, required).publish_local()

    def append_pass(self, passed: ValidatedTestPass) -> None:
        if self.unavailable:
            return
        try:
            record = {"tree": passed.tree.tree, "commit": passed.tree.commit,
                      "at": datetime.now(UTC).isoformat(), "host": host_name(),
                      "checkout": str(self.repo.resolve()), "suites": self.suites, "source": self.source,
                      "kind": "full" if isinstance(passed.selection, FullSuite) else "affected"}
            if isinstance(passed.selection, FullSuite):
                record["reason"] = passed.selection.reason
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as ledger:
                line = (json.dumps(record) + "\n").encode("utf-8")
                if os.write(ledger.fileno(), line) != len(line):
                    raise OSError("incomplete test pass write")
        except (OSError, ValueError) as error:
            self.report_error(error)
        else:
            if isinstance(passed.required, FullSuite):
                (gate_state_dir() / "full-required").unlink(missing_ok=True)


@dataclass(frozen=True)
class PendingTestPass:
    ledger: PassedTreeLedger
    selection: AffectedSelection | FullSuite
    discovered: Sequence[tuple[str, Path]]
    required: FullSuite | NoFullRunRequired

    def coverage_matches(self) -> bool:
        return not self.discovered or list(self.discovered) == discover_test_modules(self.ledger.repo)

    def publish_if_eligible(self, clean_tree: str, modules_match: bool) -> None:
        tested = self.ledger.tree
        if modules_match and isinstance(tested, CleanTestTree) and tested.tree == clean_tree:
            self.ledger.append_pass(ValidatedTestPass(tested, self.selection, self.required))

    def publish_local(self) -> None:
        if self.ledger.unavailable or isinstance(self.ledger.tree, UnrecordableTestTree):
            return
        try:
            modules_match = self.coverage_matches()
            ending = clean_test_tree(self.ledger.repo)
        except (GateRefused, OSError, ValueError) as error:
            self.ledger.report_error(error)
            return
        if isinstance(ending, CleanTestTree):
            self.publish_if_eligible(ending.tree, modules_match)


@dataclass(frozen=True)
class PendingEmptyAffectedPass(PendingTestPass):
    started_at: float


def finalize_gate(cloud: AssignedCloudGateRoute, routed: RoutedGateTree, run: GateRun) -> GateRun:
    """Validate the checkout and publish an eligible pass."""
    pending = routed.pending_pass
    modules_match = False
    tested_tree_matches = True
    if isinstance(pending, PendingTestPass):
        tested = pending.ledger.tree
        try:
            modules_match = pending.coverage_matches()
        except (OSError, ValueError) as error:
            raise GateRefused(str(error)) from error
        tested_tree_matches = isinstance(tested, UnrecordableTestTree) or tested.tree == routed.tree
    tree, dirty = read_gate_checkout(cloud, routed.repo)
    if tree != routed.tree or not tested_tree_matches:
        raise GateRefused("The checkout changed during the gate")
    if isinstance(pending, PendingEmptyAffectedPass):
        # No test ran, so the gate writes no pass. The next run selects from the last tree that tests passed.
        notice = no_tests_notice(pending.selection, len(pending.discovered))
        record_gate_run(pending.ledger, (), (), {}, {}, started_at=pending.started_at, wall_s=0.0,
                        hold_wait_s=0.0, selection=pending.selection, reused=False, reason=notice, status=0,
                        max_jobs=0, peak_mib=0.0, cap_mib=0.0, aborted=False, mode=SuiteMode.TARGETED,
                        tests_ran=False)
        # run_gate_command prints the notice as the last line, where a reader of the result looks.
        _NO_TESTS_NOTICE.get().append(notice)
    elif run.passed and not dirty and isinstance(pending, PendingTestPass):
        pending.publish_if_eligible(tree, modules_match)
    return run


# run_gate_command gives each gate its own list. The gate can run in a copied context, so the list is shared, not set.
_NO_TESTS_NOTICE: ContextVar[list[str]] = ContextVar("no_tests_notice", default=[])


def no_tests_notice(selection: AffectedSelection | FullSuite, total: int) -> str:
    base = selection.base.commit[:12] if isinstance(selection, AffectedSelection) else "none"
    return f"no test ran. 0 of {total} modules are affected (base {base}). This is not a pass."


def full_required() -> FullSuite | NoFullRunRequired:
    marker = gate_state_dir() / "full-required"
    try:
        value = cast(dict[str, object], json.loads(marker.read_text()))
        return FullSuite(f"last nightly run was red ({value['tree']}, {value['at']})")
    except FileNotFoundError:
        return NO_FULL_RUN_REQUIRED
    except (OSError, ValueError, KeyError, TypeError) as error:
        return FullSuite(f"last nightly run was red (unreadable marker: {error})")


def report_selection(selection: AffectedSelection | FullSuite, total: int) -> None:
    if isinstance(selection, FullSuite):
        print(f"full suite: {selection.reason}", flush=True)
        return
    when = datetime.fromisoformat(selection.base.at).astimezone(user_zone()).strftime("%Y-%m-%d %H:%M:%S %Z")
    details = ""
    selection_s = 0.0
    if isinstance(run := selection.run, SelectionRun):
        selection_s = run.total_s
        details = (f" (cache {run.cache_hits} hits, {run.cache_misses} misses; read {run.cache_read_s:.1f} s, "
                   + f"extract {run.extracted_files} files {run.extraction_s:.1f} s, graph {run.graph_s:.1f} s, "
                   + f"other {run.other_s:.1f} s; lock {run.lock.value})")
    print(f"affected: {len(selection.modules)} of {total} modules (base {selection.base.commit[:12]}, {when}), "
          + f"{len(selection.changed_files)} changed files, selected in {selection_s:.1f} s{details}", flush=True)
    if isinstance(records := selection.records, RecordsFresh | RecordsTooOld):
        newest = records.newest.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M %Z")
        print(f"read records: newest full run {newest}, {records.age_hours()} h old; limit {records.limit_hours} h",
              flush=True)
    if len(selection.modules) <= 10:
        print(", ".join(f"{path.parent.name}/{path.name}" for path in selection.modules) or "(none)", flush=True)


def placement_selection_file(repo: Path) -> Path | None:
    """The queue keeps one assignment file across attempts, even when it starts a new gate process."""
    path = os.environ.get("BUILDLOG_PLACEMENT_FILE")
    if not path or not isinstance(routed_gate_tree(repo), RoutedGateTree):
        return None
    return Path(path + ".selection")


def placement_selection(ledger: PassedTreeLedger, paths: list[Path], dirty: set[str]) -> AffectedSelection | FullSuite:
    repo = ledger.repo
    saved = placement_selection_file(repo)
    if saved is None:
        return select_affected(repo, ledger.certified_base(), paths, dirty, state_dir=gate_state_dir())

    # Bind the list to the request and the exact checkout. Refuse a changed input on a replacement target.
    routed = routed_gate_tree(repo)
    assert isinstance(routed, RoutedGateTree)
    commit = ledger.tree.commit if isinstance(ledger.tree, CleanTestTree) else checked_git(repo, "rev-parse", "HEAD")
    names = {str(path.relative_to(repo)): path for path in paths}
    inputs = [os.environ["BUILDLOG_PLACEMENT_EPISODE"], str(repo), commit, routed.tree, sorted(dirty), sorted(names)]
    if not saved.exists():
        selection = select_affected(repo, ledger.certified_base(), paths, dirty, state_dir=gate_state_dir())
        result: object = selection.reason if isinstance(selection, FullSuite) else [
            selection.base.commit, selection.base.at, selection.changed_files,
            [str(path.relative_to(repo)) for path in selection.modules]]
        if create_text_atomic(saved, json.dumps([inputs, result])):
            return selection

    try:
        previous, result = cast(tuple[object, object], json.loads(saved.read_text()))
        if previous != inputs:
            raise GateRefused("The checkout or module list changed between gate attempts")
        if isinstance(result, str):
            return FullSuite(result)
        base, at, changed, selected = cast(tuple[object, object, object, object], result)
        if not isinstance(base, str) or not isinstance(at, str):
            raise ValueError("invalid certified base")
        return AffectedSelection(CertifiedBase(base, at), affected_modules.scan_strings(changed),
                                 tuple(names[name] for name in affected_modules.scan_strings(selected)))
    except (KeyError, ValueError, TypeError) as error:
        raise GateRefused(f"Cannot read the gate selection from {saved}: {error}") from error


def select_targeted_modules(repo: Path, tested_tree: CleanTestTree | UnrecordableTestTree,
                            modules: Sequence[tuple[str, Path]], *,
                            source: Literal["tests-only", "checkpoint"] = "tests-only"
                            ) -> tuple[AffectedSelection | FullSuite, PassedTreeLedger]:
    """Select affected tests against the tree that the caller will test."""
    if not modules:
        raise GateRefused("the test list is empty")
    ledger = PassedTreeLedger(repo, source, tested_tree, sorted({suite for suite, _ in modules}))
    dirty = set(tested_tree.dirty_paths) if isinstance(tested_tree, UnrecordableTestTree) else set[str]()
    selection = placement_selection(ledger, [path for _, path in modules], dirty)
    report_selection(selection, len(modules))
    return selection, ledger


class GateFolderAllocation(Enum):
    NOT_ALLOCATED = auto()


@dataclass
class GateFolderJournal:
    sha: str
    branch: str
    step: str
    start: gate_record.GateFolderStart | GateFolderAllocation = GateFolderAllocation.NOT_ALLOCATED
    end_write_finished: bool = False


_ACTIVE_GATE_FOLDER_JOURNAL: ContextVar[GateFolderJournal | None] = ContextVar(
    "active_gate_folder_journal", default=None)


def gate_folder_end(start: gate_record.GateFolderStart, end: gate_record.GateEnd) -> gate_record.GateFolderEnd:
    fields: gate_record.GateFolderEnd = {"pid": start["pid"], "suite_folders": [start["folder"]], "end": end}
    if "process_start" in start:
        fields["process_start"] = start["process_start"]
    if "boot_id" in start:
        fields["boot_id"] = start["boot_id"]
    return fields


def gate_run_end(status: int, *, tests_ran: bool = True) -> gate_record.GateEnd:
    if _GATE_RECEIVED_SIGTERM.get():
        return "sigterm"
    return "red" if status else "normal" if tests_ran else "no-tests"


def record_gate_run(ledger: PassedTreeLedger, executions: Sequence[GateJobResult],
                    results: Sequence[GateJobResult], suite_started: dict[str, float],
                    suite_finished: dict[str, float], *, started_at: float, wall_s: float,
                    hold_wait_s: float, selection: AffectedSelection | FullSuite | SelectedModules, reused: bool,
                    reason: str, status: int, max_jobs: int, peak_mib: float, cap_mib: float,
                    aborted: bool, mode: SuiteMode,
                    folder_start: gate_record.GateFolderStart | GateFolderAllocation = GateFolderAllocation.NOT_ALLOCATED,
                    tests_ran: bool = True) -> None:
    """Build one gate record without changing the gate verdict."""
    end = gate_run_end(status, tests_ran=tests_ran)
    try:
        slow_test_s = gate_record.slow_test_s()
        recorded_executions = [
            gate_record.Execution(job.suite, job.module, job.seconds, job.cpu_seconds,
                                  job.peak_mib, job.returncode, job.restart, job.times, job.output,
                                  wall_clock=job.wall_clock)
            for job in executions
        ]
        modules = gate_record.module_runs(recorded_executions, slow_test_s)
        suites: list[gate_record.SuiteRun] = [
            {"suite": suite, "wall_s": suite_finished.get(suite, began) - began,
             "status": int(any(job.returncode for job in results
                               if job.kind is GateJobKind.TEST_MODULE and job.suite == suite))}
            for suite, began in suite_started.items()
        ]
        tested = ledger.tree
        if not isinstance(folder_start, GateFolderAllocation):
            sha, branch = folder_start["sha"], folder_start["branch"]
        elif isinstance(tested, CleanTestTree):
            sha, branch = tested.commit, tested.branch
        else:
            sha, branch = checked_git(ledger.repo, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").splitlines()
        run: gate_record.GateRun = {
            "started_at": store.utc_iso(started_at), "ended_at": store.utc_iso(datetime.now(UTC).timestamp()),
            "wall_s": wall_s, "hold_wait_s": hold_wait_s,
            "selection": ("reused" if reused else "subset" if isinstance(selection, SelectedModules)
                          else "affected" if isinstance(selection, AffectedSelection) else "full"),
            "reason": reason,
            "vcpus": os.cpu_count() or 1,
            "status": status, "max_jobs": max_jobs, "peak_mib": peak_mib, "cap_mib": cap_mib,
            "checkout": str(ledger.repo), "branch": branch, "sha": sha,
            "tree": tested.tree if isinstance(tested, CleanTestTree) else "",
            "source": ledger.source, "step": mode.value, "aborted": aborted,
            "end": end, "suite_folders": [],
            "dirty": isinstance(tested, UnrecordableTestTree),
            "dirty_paths": list(tested.dirty_paths[:50]) if isinstance(tested, UnrecordableTestTree) else [],
            "dirty_path_count": len(tested.dirty_paths) if isinstance(tested, UnrecordableTestTree) else 0,
            "suites": suites, "modules": modules, "slow_test_s": slow_test_s,
        }
        if not isinstance(folder_start, GateFolderAllocation):
            run.update(pid=folder_start["pid"], suite_folders=[folder_start["folder"]])
            if "process_start" in folder_start:
                run["process_start"] = folder_start["process_start"]
            if "boot_id" in folder_start:
                run["boot_id"] = folder_start["boot_id"]
    except Exception as error:
        gate_record.report_not_written(error)
        if not isinstance(folder_start, GateFolderAllocation):
            gate_record.write_gate_folder_event(gate_folder_end(folder_start, end), report_failure=False)
        return
    gate_record.write_gate_run(run, recorded_executions)


def python_shim(repo: Path) -> Path:
    """Use the Python shim from the tested checkout."""
    shim = repo / "scripts" / "lib" / "py"
    if not shim.is_file():
        raise GateRefused(f"Python shim not found: {shim}")
    return shim


def module_runner(repo: Path) -> Path:
    """Use the test runner from the tested checkout."""
    runner = repo / "scripts" / "test_times" / "module_run.py"
    if not runner.is_file():
        raise GateRefused(f"test runner not found: {runner}")
    return runner


def gate_suite_parent(repo: Path, location: GateSuiteLocation) -> PreparedTestRunsParent:
    """Prepare the suite parent for this checkout."""
    try:
        if isinstance(location, MacLinuxGuestGateParent):
            parent = location.path
            if parent.resolve() != parent or parent.is_relative_to(location.account_home.resolve()):
                raise GateRefused(f"{parent}: the guest gate folder must be a directory outside the account home")
        elif isinstance(location, GateBoxParent):
            parent = location.path
        else:
            parent = build_folders.test_runs_parent(repo, placement=build_folders.TestRunPlacement.GATE)
        if build_folders.gate_parent_in_checkout(parent):
            raise GateRefused(f"{parent}: the gate folder is inside a Git checkout")
        if isinstance(location, (CheckoutTestRuns, MacLinuxGuestGateParent)):
            build_folders.make_test_runs_parent(parent)
    except (OSError, RuntimeError, build_folders.InvalidFolderForm, git_files.GitFilesError) as error:
        raise GateRefused(f"cannot prepare the test-runs parent for {repo}: {error}") from error
    if not parent.is_dir() or not os.access(parent, os.W_OK):
        raise GateRefused(f"the test runner requires a writable gate folder at {parent}")
    return PreparedTestRunsParent(parent)


_GATE_TEST_PARENT_NAME = "gate-tests"
OLD_GATE_TEST_PARENT_NAME = "merge-gate-tests"


def gate_test_parent(fixture_run: Path) -> Path:
    """Return the parent of the gate test fixtures."""
    return fixture_run / _GATE_TEST_PARENT_NAME


def report_retained_gate_test_folders(parent: Path) -> None:
    fixture_runs = sorted(
        fixture_run
        for name in (_GATE_TEST_PARENT_NAME, OLD_GATE_TEST_PARENT_NAME)
        for fixture_run in parent.glob(f"mg-*/{name}")
    )
    for fixture_run in fixture_runs:
        if fixture_run.is_symlink() or fixture_run.parent.is_symlink():
            continue
        try:
            folders = sorted(fixture_run.iterdir())
        except FileNotFoundError:
            continue
        for folder in folders:
            if not folder.is_symlink() and folder.is_dir():
                report_retained_gate_folder(str(folder), "an earlier test fixture created this folder")


_GATE_RECEIVED_SIGTERM: ContextVar[bool] = ContextVar("gate_received_sigterm", default=False)
_AWS_GATE_SETTLEMENT_REQUIRED: ContextVar[bool] = ContextVar("aws_gate_settlement_required", default=False)


@contextmanager
def unwind_aws_gate_on_interrupt() -> Generator[None]:
    """Let the AWS route report settlement before the gate exits."""
    token = _AWS_GATE_SETTLEMENT_REQUIRED.set(True)
    try:
        with unwind_gate_on_sigterm():
            yield
    finally:
        _AWS_GATE_SETTLEMENT_REQUIRED.reset(token)


@contextmanager
def unwind_gate_on_sigterm(*, settle_sigint: bool = False) -> Generator[None]:
    """Finish test cleanup before the default action for a stop signal."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handlers = {
        signum: handler
        for signum in cancellation.CANCELLATION_SIGNALS
        if (handler := signal.getsignal(signum)) is signal.SIG_DFL
        or (signum is signal.SIGINT and handler is signal.default_int_handler)
    }
    if not handlers:
        yield
        return
    token = _GATE_RECEIVED_SIGTERM.set(False)
    stopped_by: signal.Signals | None = None
    interrupted_journal: GateFolderJournal | None = None

    def terminate(number: int, _frame: object) -> None:
        nonlocal stopped_by, interrupted_journal
        if stopped_by is not None:
            return
        stopped_by = signal.Signals(number)
        _ = _GATE_RECEIVED_SIGTERM.set(stopped_by is signal.SIGTERM)
        interrupted_journal = _ACTIVE_GATE_FOLDER_JOURNAL.get()
        if stopped_by is signal.SIGINT and (settle_sigint or handlers[stopped_by] is signal.default_int_handler):
            request: SystemExit | KeyboardInterrupt = KeyboardInterrupt()
        elif stopped_by is not signal.SIGTERM and not (
                stopped_by is signal.SIGINT and _AWS_GATE_SETTLEMENT_REQUIRED.get()):
            # These signals keep the immediate exit.
            try:
                write_interrupted_end()
            finally:
                _ = signal.signal(stopped_by, signal.SIG_DFL)
                signal.raise_signal(stopped_by)
            return
        else:
            request = SystemExit(128 + number)
        cancellation.stop(request)

    def write_interrupted_end() -> None:
        if interrupted_journal is not None and not interrupted_journal.end_write_finished:
            start = interrupted_journal.start
            if not isinstance(start, GateFolderAllocation):
                with cancellation.defer_cleanup_signals():
                    gate_record.write_gate_folder_event(gate_folder_end(start, gate_run_end(1)))
                    interrupted_journal.end_write_finished = True

    def restore_handlers() -> None:
        for signum, handler in handlers.items():
            _ = signal.signal(signum, handler)
        _GATE_RECEIVED_SIGTERM.reset(token)
        if (stopped_by is not None and handlers[stopped_by] is signal.SIG_DFL
                and (stopped_by is not signal.SIGINT or not settle_sigint)):
            signal.raise_signal(stopped_by)

    try:
        for signum in handlers:
            _ = signal.signal(signum, terminate)
        yield
    finally:
        # The handler ignores later stop signals until the fallback ends.
        try:
            write_interrupted_end()
        finally:
            restore_handlers()


IMPORT_ONE = """
from importlib import import_module
from pathlib import Path
import sys

repo = Path.cwd()
relative = Path(sys.argv[1])
path = (repo / relative).resolve(strict=True)
if not path.is_relative_to(repo):
    raise RuntimeError(f"Import path leaves the checkout: {relative}")
parts = relative.with_suffix("").parts
if relative.name == "__init__.py" and len(parts) > 1:
    parts = parts[:-1]
sys.path.insert(0, str(repo))
try:
    spec = import_module(".".join(parts)).__spec__
except SystemExit as error:
    raise RuntimeError(f"The import exited: {relative}") from error
if spec is None or spec.origin is None or Path(spec.origin).resolve() != path:
    raise RuntimeError(f"The import used a different file: {relative}")
"""

IMPORT_BATCH = """
import subprocess
import sys

program, check, *paths = sys.argv[1:]
for path in paths:
    result = subprocess.run([program, "-IB", "-c", check, path], check=False)
    if result.returncode:
        print(f"Python import failed: {path}", file=sys.stderr)
        raise SystemExit(1)
"""


# Paths from top300_modules.tsv in descending order of median CPU time.
COST_MODULES: tuple[str, ...] = (
    "build_queue/test_admission_service.py",
    "review_links/test_list_page.py",
    "message/test_send.py",
    "aws_target/test_real_aws_cli.py",
    "direct/test_verify_step_routes.py",
    "direct/test_assign_launcher.py",
    "direct/test_verify_wait_holder.py",
    "review_links/test_list_page_changes.py",
    "direct/test_verify_routing_rule.py",
    "review_links/test_serve_new_items.py",
    "hooks/test_codex_hooks.py",
    "direct/test_verify_step_list.py",
    "review_links/test_serve_studio.py",
    "direct/test_verify_tree_cancel_lint.py",
    "review_links/test_list_page_schedule.py",
    "agents/test_stop_resume.py",
    "direct/test_verify_doc_checkout.py",
    "production/test_production_lifecycle.py",
    "aws_target/test_cloud_gate.py",
    "aws_target/test_gpu_size_trial.py",
    "direct/test_verify_ssh_targets_retained.py",
    "review_links/test_change_page.py",
    "style/test_style_proposals.py",
    "aws_target/test_gate_box.py",
    "lib/test_source_scans.py",
    "production/test_worker.py",
    "review_links/test_review_page.py",
    "production/test_change_review.py",
    "direct/test_verify_mac_signal_boundaries.py",
    "direct/test_verify_wait_recovery.py",
    "direct/test_assign_claude.py",
    "direct/test_verify_lint_repair_grant.py",
    "direct/test_verify_token_memory_history.py",
    "lint/test_sweep.py",
    "build_targets/test_mac_linux.py",
    "review_links/test_list_page_rows.py",
    "production/test_merge_checkpoint_bump.py",
    "copies/test_copy_order_allocation.py",
    "direct/test_verify_lint_local_writes.py",
    "accounts/test_accounts.py",
    "build_queue/test_placement.py",
    "production/test_fast_track_restore.py",
    "production/test_merge_checkpoint_rerun_interrupt.py",
    "build_queue/test_memory_feed_render.py",
    "lib/test_models_registry.py",
    "production/test_gate_suites_mac.py",
    "lib/test_build_copies.py",
    "lint/test_memory_admit.py",
    "mac_test/test_offload_lifecycle.py",
    "production/test_add_unit_rerun.py",
    "style/test_style_sync.py",
    "direct/test_verify_checks_fail_closed.py",
    "direct/test_verify_token_reservation.py",
    "production/test_mac_run.py",
    "direct/test_verify_lint_free_mac_repairs.py",
    "production/test_fast_track_recovery.py",
    "production/test_merge_checkpoint_promotion.py",
    "review_links/test_review_page_filters.py",
    "review_links/test_review_page_saves.py",
    "direct/test_verify_token_renew.py",
    "production/test_merge_checkpoint_batch_validation.py",
    "review_links/test_review_page_snapshots.py",
    "test_times/test_coverage_overlap_exec.py",
    "production/test_add_unit.py",
    "statusline/test_statusline.py",
    "copies/test_review_remote_copies.py",
    "agents/test_models_conf_publish.py",
    "direct/test_verify_hold_signals.py",
    "mac_test/test_mac_return_receipts.py",
    "production/test_gate_suites_reruns.py",
    "direct/test_review_launcher.py",
    "test_times/test_coverage_overlap_ownership.py",
    "review_links/test_list_page_firefox_links.py",
    "worktree/test_worktrees_migration.py",
    "style/test_style_ledger.py",
    "lint/test_sweep_finished.py",
    "direct/test_verify_ssh_targets_routing.py",
    "build_targets/test_mac_linux_reports.py",
    "build_targets/test_mac_linux_reset.py",
    "direct/test_assign_claude_records.py",
    "lib/test_build_folders.py",
    "agents/test_agent_exec.py",
    "worktree/test_worktrees.py",
    "review_links/test_images.py",
    "direct/test_review_launcher_style.py",
    "hooks/test_hook_dispatch.py",
    "production/test_checkpoint_gate.py",
    "lib/test_live_state_tests.py",
    "worktree/test_worktrees_landed.py",
    "direct/test_verify_mac_only_results.py",
    "review_links/test_serve.py",
    "copies/test_copies_workspace.py",
    "direct/test_verify_lint_berth_copy.py",
    "copies/test_copy_order_remote.py",
    "review_links/test_serve_actions.py",
    "direct/test_verify_result_environment.py",
    "direct/test_verify_lint_tool_failures.py",
    "copies/test_copies_checkout.py",
    "review_links/test_accounts_page.py",
    "build_queue/test_memory_feed.py",
    "production/test_gate_suites_signals.py",
    "production/test_fast_track_checks.py",
    "production/test_merge_checkpoint_batch.py",
    "production/test_gate_default_placement.py",
    "production/test_gate_test_times.py",
    "agents/test_shutdown_cli_remote.py",
    "build_queue/test_memory_feed_controls.py",
    "production/test_unit_move.py",
    "copies/test_copies_gate.py",
    "production/test_staff.py",
    "direct/test_verify_lint_free_mac.py",
    "agents/test_shutdown_cli.py",
    "mac_test/test_mac_test.py",
    "direct/test_verify_mac_only.py",
    "message/test_send_routing.py",
    "production/test_gate_suites_jobs.py",
    "direct/test_assign_claude_follow.py",
    "review_links/test_list_page_delivery.py",
    "production/test_merge_checkpoint_batch_claims.py",
    "mac_test/test_offload_forward.py",
    "direct/test_verify_lint_judgment.py",
    "direct/test_verify_token_cancellation.py",
    "build_targets/test_mac_linux_commands.py",
    "mac_test/test_mac_return_restart.py",
    "direct/test_verify_ssh_targets_routing_lint.py",
    "herdr/test_turn_end.py",
    "mac_test/test_offload_mirror.py",
    "production/test_broadcast.py",
    "direct/test_verify_mac_only_retry.py",
    "test_times/test_coverage_overlap.py",
    "direct/test_verify_python_starts.py",
    "direct/test_review_launcher_records.py",
    "agents/test_restart.py",
    "statusline/test_statusline_branches.py",
    "direct/test_verify_session_tmpdir.py",
    "production/test_gate_promotion.py",
    "style/test_style_ledger_findings.py",
    "production/test_gate_suites_admission.py",
    "production/test_fast_track_queue.py",
    "direct/test_verify_verbs.py",
    "mac_test/test_offload_cleanup.py",
    "production/test_fast_track_push.py",
    "hooks/test_berth_hook.py",
    "copies/test_copy_order_verify.py",
    "mac_test/test_offload_commands.py",
    "aws_target/test_aws_trial.py",
    "copies/test_copy_order_wait.py",
    "direct/test_verify_ssh_targets_routing_pins.py",
    "copies/test_copies_run.py",
    "review_links/test_list_page_firefox.py",
    "direct/test_verify_build_key.py",
    "direct/test_verify_lint_taplo.py",
    "mac_test/test_offload.py",
    "direct/test_progress_history.py",
    "agents/test_shutdown_cli_rename.py",
    "direct/test_review_launcher_delivery.py",
    "lib/test_scratch.py",
    "production/test_merge_checkpoint_batch_publish.py",
    "direct/test_verify_lint_scope.py",
    "build_targets/test_mac_linux_bundles.py",
    "production/test_demote_showrunner.py",
    "message/test_send_alerts.py",
    "test_times/test_module_run.py",
    "direct/test_verify_ssh_targets_routing_cost.py",
    "statusline/test_statusline_identity.py",
    "review_links/test_new_item_dialog.py",
    "worktree/test_worktrees_checkout.py",
    "production/test_fast_track.py",
    "production/test_gate_recovery.py",
    "production/test_gate_suites_resources.py",
    "production/test_gate_suites_types.py",
    "production/test_ci_points.py",
    "direct/test_verify_ssh_targets_retry.py",
    "agents/test_set_model.py",
    "production/test_merge_checkpoint_rerun_publication.py",
    "style/test_style_ledger_sites.py",
    "backup/test_state_backup.py",
    "direct/test_verify_lint_free_mac_linux_only.py",
    "production/test_gate_targeted.py",
    "direct/test_verify_token_queue.py",
    "aws_target/test_aws_page.py",
    "build_queue/test_memory_feed_history.py",
    "mac_test/test_failed_probe_mark.py",
    "direct/test_review_launcher_trees.py",
    "copies/test_copy_guard_sources.py",
    "buildlog/test_report.py",
    "direct/test_verify_ssh_targets_routing_dispatch.py",
    "direct/test_verify_mac_disk_leave.py",
    "mac_test/test_mac_return.py",
    "production/test_merge_checkpoint_batch_conflicts.py",
    "build_queue/test_admission_client.py",
    "direct/test_verify_token_mac_step.py",
    "production/test_merge_checkpoint_batch_resume.py",
    "direct/test_verify_token_wait.py",
    "copies/test_remote_copies.py",
    "message/test_roster.py",
    "style/test_style_ledger_tickets.py",
    "production/test_gate_suites.py",
    "copies/test_copies_removal.py",
    "review_links/test_answer_sources.py",
    "agents/test_shutdown_cli_cleanup.py",
    "direct/test_verify_lint_fix_limit.py",
    "message/test_send_batches.py",
    "production/test_gate.py",
    "production/test_merge_checkpoint_receipts.py",
    "production/test_gate_checkout.py",
    "mac_test/test_offload_cleanup_results.py",
    "direct/test_verify_nix_shell.py",
    "settings/test_settings_local_keys.py",
    "review_links/test_list_page_firefox_studio.py",
    "review_links/test_page_frame.py",
    "direct/test_verify_lint_edits.py",
    "production/test_merge_checkpoint.py",
    "mac_test/test_offload_cleanup_leftovers.py",
    "hooks/test_stop_direct_continue.py",
    "agents/test_detached_runs.py",
    "production/test_merge_checkpoint_rerun_groups.py",
    "direct/test_phase_reservation.py",
    "herdr/test_herdr.py",
    "production/test_merge_checkpoint_batch_interrupt.py",
    "production/test_add_showrunner.py",
    "direct/test_end_session.py",
    "production/test_gate_modules.py",
    "direct/test_verify_mac_retry_hold.py",
    "herdr/test_worker_panes.py",
    "style/test_style_plan_gate.py",
    "mac_test/test_offload_claims.py",
    "direct/test_claude_worker.py",
    "copies/test_copy_order.py",
    "mac_test/test_mac_queue_run.py",
    "production/test_merge_checkpoint_second_origin.py",
    "direct/test_verify_lint_cache_versions.py",
    "direct/test_verify_dev_features_execution.py",
    "review_links/test_list_page_firefox_actions.py",
    "direct/test_verify_ssh_targets_results.py",
    "production/test_merge_checkpoint_ancestry.py",
    "direct/test_verify_ssh_targets.py",
    "direct/test_verify_token_handoff.py",
    "production/test_staff_test_support.py",
    "production/test_gate_suites_cloud.py",
    "herdr/test_herdr_sessions.py",
    "worktree/test_worktrees_rename.py",
    "direct/test_verify_hold_wait.py",
    "build_targets/test_mac_linux_retries.py",
    "direct/test_verify_tree_cancel.py",
    "direct/test_verify_hold_steps.py",
    "message/test_notifier.py",
    "production/test_the_list.py",
    "production/test_merge_checkpoint_batch_stop.py",
    "direct/test_verify_run_place.py",
    "build_queue/test_queue_place.py",
    "direct/test_verify_release_ack.py",
    "direct/test_verify_final_targets.py",
    "production/test_gate_ledger.py",
    "production/test_gate_push.py",
    "mac_test/test_offload_probe.py",
    "direct/test_verify_token_detach.py",
    "message/test_repeat_guard.py",
    "production/test_roles_audit.py",
    "build_hold/test_build_hold.py",
    "build_queue/test_memory_hover.py",
    "lint/test_removal_bwrap.py",
    "review_links/test_review_repairs.py",
    "direct/test_verify_mac_local_release.py",
    "production/test_add_unit_accounts.py",
    "direct/test_verify_mac_results.py",
    "lint/test_tmp_sweep.py",
    "direct/test_prepare_run.py",
    "direct/test_verify_dev_feature_commands.py",
    "review_links/test_list_page_delivery_repair.py",
    "aws_target/test_deploy.py",
    "production/test_merge_checkpoint_validation.py",
    "direct/test_verify_step_state.py",
    "direct/test_verify_mac_wait_records.py",
    "mac_test/test_copy_watch.py",
    "review_links/test_console.py",
    "production/test_obsolete_records.py",
    "build_targets/test_mac_linux_stream.py",
    "direct/test_verify_tree_cancel_reacquire.py",
    "production/test_merge_checkpoint_rerun_return.py",
    "direct/test_verify_mac_arguments.py",
    "style/test_add_style.py",
    "buildlog/test_record.py",
    "direct/test_detached_tree_cancel.py",
    "production/test_merge_checkpoint_rerun.py",
    "direct/test_verify_step_routes_lint.py",
    "production/test_merge_checkpoint_rerun_handoff.py",
    "agents/test_models_conf_publish_writers.py",
    "direct/test_verify_token_history.py",
    "buildlog/test_vault_pull.py",
    "direct/test_verify_hold_lint.py",
    "production/test_merge_checkpoint_base_red.py",
    "worktree_delete/test_perform_deletion_rerun.py",
    "production/test_merge_checkpoint_commands.py",
    "whoami/test_quota_alert_recovery.py",
    "direct/test_verify_lint_fixes.py",
    "style/test_style_plan_renames.py",
    "direct/test_assign_claude_claims.py",
    "review_links/test_for_you_page.py",
    "direct/test_assign_claude_claim_follow.py",
)


COMPILE_KEY = "hooks/test_session_start_pane_record.py"
COMPILE_MODULES = (
    "message/test_send.py", "copies/test_copies_gate.py", "direct/test_verify_step_routes.py",
    "direct/test_assign_launcher.py", "production/test_checkpoint_gate.py", "agents/test_agent_exec.py",
    "build_targets/test_mac_linux.py", "statusline/test_statusline.py", "herdr/test_herdr.py",
)
SIX_KEY = "hooks/test_session_start_ste.py"
A_KEY = "hooks/test_session_start_temp_root.py"
B_KEY = "hooks/test_staff_hold.py"
SIX_MODULES = (
    "message/test_send.py", "direct/test_verify_doc_checkout.py", "direct/test_assign_launcher.py",
    "production/test_merge_checkpoint_rerun_publication.py", "review_links/test_list_page_changes.py",
    "aws_target/test_real_aws_cli.py",
)


def measurement_modules(paths: tuple[str, ...]) -> tuple[str, ...]:
    if len(paths) != 1:
        return ()
    key = paths[0].removeprefix("scripts/")
    if key == "direct/test_verify_step_routes.py":
        return (key,)
    if key == COMPILE_KEY:
        return COMPILE_MODULES
    if key == SIX_KEY:
        return SIX_MODULES
    if key not in (A_KEY, B_KEY):
        return ()
    return tuple(module for index, module in enumerate(COST_MODULES)
                 if (index % 4 in (0, 3)) == (key == A_KEY)
                 and not module.startswith("production/test_merge_checkpoint")
                 and module not in (SIX_KEY, A_KEY, B_KEY))


COMPILE_CLASSES = ("checkout", "fixture", "library", "other")


class CompileReport(TypedDict):
    files: dict[str, dict[str, list[int]]]
    programs: dict[str, list[int]]
    hits: dict[str, int]
    reasons: dict[str, int]
    tags: dict[str, int]
    missing: int
    missing_cpu: float
    trace_cpu: float


@dataclass
class CompileTotals:
    # Each pair holds a count and thread CPU in nanoseconds.
    files: dict[str, dict[str, list[int]]] = field(default_factory=lambda: {k: {} for k in COMPILE_CLASSES})
    programs: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    hits: dict[str, int] = field(default_factory=dict[str, int])
    reasons: dict[str, int] = field(default_factory=dict[str, int])
    tags: dict[str, int] = field(default_factory=dict[str, int])
    missing: int = 0
    missing_cpu: float = 0
    trace_cpu: float = 0

    def add(self, kind: str, path: str, program: str, reason: str, count: int, ns: int) -> None:
        for table, key in ((self.files[kind], path), (self.programs, program)):
            row = table.setdefault(key, [0, 0])
            row[0] += count
            row[1] += ns
        if reason:
            self.reasons[reason] = self.reasons.get(reason, 0) + count

    def merge(self, other: CompileTotals) -> None:
        for table, source in ((self.hits, other.hits), (self.reasons, other.reasons), (self.tags, other.tags)):
            for key, value in source.items():
                table[key] = table.get(key, 0) + value
        for kind in (*COMPILE_CLASSES, "programs"):
            target = self.programs if kind == "programs" else self.files[kind]
            rows = other.programs if kind == "programs" else other.files[kind]
            for name, (count, ns) in rows.items():
                row = target.setdefault(name, [0, 0])
                row[0] += count
                row[1] += ns
        self.missing += other.missing
        self.missing_cpu += other.missing_cpu
        self.trace_cpu += other.trace_cpu

    def report(self, module: str, *, rankings: bool = False) -> None:
        total = 0
        for kind, table in self.files.items():
            count = sum(row[0] for row in table.values())
            ns = sum(row[1] for row in table.values())
            total += ns
            print("L643COMPILE CLASS", module, kind, count, f"{ns / 1e9:.9f}", self.hits.get(kind, 0))
        program_ns = sum(row[1] for row in self.programs.values())
        print("L643COMPILE CPU", module, f"compile={total / 1e9:.9f}", f"trace={self.trace_cpu:.9f}",
              f"missing={self.missing}", f"missingCPU={self.missing_cpu:.9f}", f"sumDeltaNs={total - program_ns}",
              "tags", json.dumps(self.tags), "checkoutMiss", json.dumps(self.reasons), flush=True)
        if rankings:
            for label, table in [*self.files.items(), ("program", self.programs)]:
                for name, (count, ns) in sorted(table.items(), key=lambda item: -item[1][1])[:40]:
                    print("L643COMPILE TOP", label, count, f"{ns / 1e9:.9f}", json.dumps(name))


def report_bytecode(repo: Path) -> None:
    scripts = repo / "scripts"
    sources = sum(not path.name.startswith("test_") for path in scripts.rglob("*.py") if path.is_file())
    files = current = 0
    for path in scripts.rglob("__pycache__/*.pyc"):
        if not path.is_file():
            continue
        files += 1
        try:
            source = Path(importlib.util.source_from_cache(str(path)))
            with path.open("rb") as stream:
                header = stream.read(16)
            if header[:8] == importlib.util.MAGIC_NUMBER + _CHECKED_HASH_FLAGS.to_bytes(4, "little"):
                current += int(header[8:] == importlib.util.source_hash(source.read_bytes()))
        except (OSError, ValueError):
            continue
    print("L643COMPILE COPY", sys.implementation.cache_tag, f"pyc={files}", f"nonTestPy={sources}",
          f"currentCheckedHash={current}", flush=True)


def measure_cases(repo: Path, location: GateBoxParent, modules: tuple[str, ...], limit_s: float = 840) -> None:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    deadline = time.monotonic() + limit_s
    detailed = modules == SIX_MODULES or len(modules) == 1
    compile_bytecode(repo)
    report_bytecode(repo)
    compilation = CompileTotals()
    print("L643COMPILE CLASS module class compiles CPU_s hits", flush=True)
    print("L643 module status CPU imports Python git bash other test missing missingCPU", flush=True)

    def single(module: str) -> subprocess.CompletedProcess[str]:
        arguments = ["--tests", "20", "--commands", "40"] if detailed else ["--commands", "1"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return subprocess.run([
            sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[3]); from scripts.test_times.module_cost import box_cost; box_cost()",
            str(location.path), "--tree", str(repo), str(deadline), "--no-bytecode", *arguments, module,
        ], cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False,
            timeout=remaining + 5)

    programs: dict[str, list[float]] = {}
    with ThreadPoolExecutor(max_workers=2 if detailed else 16) as pool:
        jobs = {pool.submit(single, module): module for module in modules}
        for job in as_completed(jobs):
            module = jobs[job]
            try:
                result = job.result()
            except (TimeoutError, OSError, subprocess.TimeoutExpired):
                print("L643CUT", module, flush=True)
                continue
            lines = result.stdout.splitlines()
            split = next((line[6:] for line in lines if line.startswith("SPLIT ")), "")
            total = next((line[10:] for line in lines if line.startswith("Trace CPU ")), "")
            if not split or not total:
                if result.stderr:
                    print("L643ERROR", module, result.returncode, result.stderr[-400:], flush=True)
                print("L643CUT", module, flush=True)
                continue
            payload = next((line.removeprefix("COMPILED ") for line in lines if line.startswith("COMPILED ")), "")
            if payload:
                stats = CompileTotals(**cast(CompileReport, json.loads(payload)))
                stats.trace_cpu = float(total)
                stats.report(module)
                compilation.merge(stats)
            else:
                print("L643COMPILE INCOMPLETE", module, flush=True)
            values, commands = split.split(" | ", 1)
            print("L643ROW", module, result.returncode, total, values, flush=True)
            rows = cast(list[tuple[str, int, float, float]], json.loads(commands))
            if detailed:
                for line in lines:
                    if not line.startswith(("SPLIT ", "COMPILED ")):
                        print(line)
                for command in sorted(rows, key=lambda entry: -entry[2])[:40]:
                    print("L643CMD", module, json.dumps(command), flush=True)
            for name, starts, cpu, imports in rows:
                row = programs.setdefault(name, [0, 0.0, 0.0])
                row[0] += starts
                row[1] += cpu
                row[2] += imports
    for name, row in sorted(programs.items(), key=lambda item: -item[1][1]):
        print("L643PROGRAM", int(row[0]), round(row[1], 6), round(row[2], 6), json.dumps(name))
    compilation.report("TOTAL", rankings=True)
    print("L643END", len(programs), flush=True)


def run_suites(repo: Path, type_dirs: Sequence[str] = (),
               module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S,
               max_running_jobs: int = DEFAULT_MAX_RUNNING_JOBS, *,
               source: Literal["tests-only", "checkpoint"] = "tests-only", full: bool = False,
               mode: SuiteMode = SuiteMode.GATE,
               machine: SharedMachine | HoldExemptNamedModuleMachine | ParentGateAssignment | WholeMachine = SHARED_MACHINE,
               suite_location: GateSuiteLocation = CHECKOUT_TEST_RUNS,
               local_grant: LocalGateAssignment | NoLocalGateGrant = NO_LOCAL_GATE_GRANT,
               selected: AllModules | SelectedModules | NamedModules = ALL_MODULES,
               imports: tuple[str, ...] = (),
               time_limit: gate_record.GateTimeLimit | gate_record.NoGateTimeLimit | gate_record.ReadGateTimeLimit = gate_record.READ_GATE_TIME_LIMIT,
               fail_fast: bool = False) -> GateRun:
    if (isinstance(suite_location, GateBoxParent) and isinstance(machine, WholeMachine)
            and isinstance(selected, SelectedModules)
            and (modules := measurement_modules(selected.paths))):
        measure_cases(repo, suite_location, modules)
    with unwind_gate_on_sigterm() if source != "checkpoint" else nullcontext():
        return _run_suites(repo, type_dirs, module_time_limit_s, max_running_jobs, source=source, full=full,
                           mode=mode, machine=machine, suite_location=suite_location, local_grant=local_grant,
                           selected=selected, imports=imports, time_limit=time_limit, fail_fast=fail_fast)


def _on_local_gate_host() -> bool:
    """Check whether this host runs the local gate provider."""
    from scripts.build_targets import target_config

    registry = target_config.read_registry(repository_if_fixture_missing=True)
    host = conf.local_host_key_name()
    for target in target_config.read_targets(purpose=target_config.RegistryRead.PLACEMENT, configuration=registry):
        if isinstance(target, target_config.LocalTarget) and target.platform == "linux":
            aliases = registry.value(f"sync.hosts.{target.name}", str, default="", allow_blank=True)
            if host == target.name or any(host == conf.host_key_name(alias.strip()) for alias in aliases.split(",")):
                return True
    return False


def _run_suites(repo: Path, type_dirs: Sequence[str], module_time_limit_s: float, max_running_jobs: int, *,
                source: Literal["tests-only", "checkpoint"], full: bool, mode: SuiteMode,
                machine: SharedMachine | HoldExemptNamedModuleMachine | ParentGateAssignment | WholeMachine,
                suite_location: GateSuiteLocation,
                local_grant: LocalGateAssignment | NoLocalGateGrant, selected: AllModules | SelectedModules | NamedModules,
                imports: tuple[str, ...],
                time_limit: gate_record.GateTimeLimit | gate_record.NoGateTimeLimit | gate_record.ReadGateTimeLimit,
                fail_fast: bool = False) -> GateRun:
    from scripts.build_queue.queue_place import HeldReservation, suite_scope_prefix
    from scripts.build_queue.step_estimator import MEMORY_PEAK_MARGIN, TYPE_PEAKS_FILE, read_measures, type_check_reservation_mib
    fail_fast = fail_fast or GATE_FAIL_FAST.get()
    shared = not isinstance(machine, WholeMachine)
    rerun_failed_modules = shared or isinstance(selected, (SelectedModules, NamedModules)) or machine.rerun_failed_modules
    named = isinstance(selected, NamedModules)
    placed = isinstance(local_grant, LocalGateAssignment)
    under_parent = isinstance(machine, ParentGateAssignment)
    needs_shared_slots = shared and not under_parent
    if under_parent:
        max_running_jobs = 1
    try:
        settings = conf.read("gate")
        factor = settings.number("whole_machine_jobs_per_cpu") if isinstance(machine, WholeMachine) else 1.0
        if isinstance(machine, WholeMachine):
            max_running_jobs = whole_machine_jobs(factor, os.cpu_count() or 1)
        rerun_limit = settings.whole("rerun.max_failed_modules")
        memory_stop_reruns = settings.whole("memory_stop_reruns") if shared else 0
        type_heap_mib = settings.whole("type_checker_heap_mib") if type_dirs else 0
    except conf.Unusable as error:
        raise GateRefused(str(error)) from error
    if shared:
        recover_gate_runs(repo)
    governor_gib = gate_memory_limit_gib() if shared else 0.0
    box_memory_stop = (machine.module_memory_stop if isinstance(machine, WholeMachine)
                       else NoBoxModuleMemoryStop.DISABLED)
    if isinstance(box_memory_stop, BoxModuleMemoryStop):
        module_memory_limit_mib = box_memory_stop.gib * 1024
        module_memory_limit_text = f"the box module memory stop of {box_memory_stop.gib:g} GiB"
    else:
        module_memory_limit_mib = governor_gib * 1024
        module_memory_limit_text = f"the memory limit of {governor_gib:g} GiB"
    report_pending_jobs = isinstance(machine, WholeMachine) and machine.report_pending_jobs
    if named and not imports:
        module_time_limit_s = math.inf
    elif module_time_limit_s <= 0:
        raise GateRefused("module time limit must be positive")
    if max_running_jobs <= 0:
        raise GateRefused("running job limit must be positive")
    absent = [name for name in type_dirs if not (repo / name).exists()]
    if absent:
        raise GateRefused(f"type dirs not found under {repo}: {', '.join(absent)}")
    type_groups = {group.module: group for group in type_check_groups(repo, type_dirs)}
    runner = module_runner(repo)
    gate_parent = gate_suite_parent(repo, suite_location)
    report_retained_gate_test_folders(gate_parent)
    hold = BuildHoldWait() if needs_shared_slots and isinstance(machine, SharedMachine) else None
    tested_tree: CleanTestTree | UnrecordableTestTree = UnrecordableTestTree("whole machine")
    if hold is not None:
        hold.wait_until_free()
    if shared and not named:
        try:
            tested_tree = clean_test_tree(repo)
        except (GateRefused, OSError) as error:
            tested_tree = UnrecordableTestTree(str(error))
            print(f"Test tree unavailable; tests cannot be reused or recorded: {str(error).replace(chr(10), '; ')}", flush=True)
        if isinstance(tested_tree, UnrecordableTestTree) and tested_tree.dirty_paths:
            print(f"Dirty checkout: {len(tested_tree.dirty_paths)} paths", flush=True)
    discovered = modules = discover_test_modules(repo)
    if not modules and not imports:
        raise GateRefused("the test list is empty")
    module_count = len(modules)
    if isinstance(selected, (SelectedModules, NamedModules)):
        paths = set(selected.paths)
        if not paths <= {str(path.relative_to(repo)) for _, path in modules}:
            raise GateRefused('selected modules are absent from the tested tree')
        modules = [(suite, path) for suite, path in modules if str(path.relative_to(repo)) in paths]
    suites = sorted({suite for suite, _ in modules})
    ledger: PassedTreeLedger | None = None
    required: FullSuite | NoFullRunRequired = NO_FULL_RUN_REQUIRED
    reused = False
    selection: AffectedSelection | FullSuite | SelectedModules | NamedModules = (
        selected if isinstance(selected, (SelectedModules, NamedModules)) else FullSuite("whole machine"))
    if shared and not named:
        ledger = PassedTreeLedger(repo, source, tested_tree, suites)
        if isinstance(selected, AllModules):
            required = full_required() if mode is SuiteMode.GATE else NO_FULL_RUN_REQUIRED
            saved = placement_selection_file(repo) if mode is SuiteMode.TARGETED else None
            reused = (not full and isinstance(required, NoFullRunRequired)
                      and (saved is None or not saved.exists()) and ledger.reuse())
            selection = FullSuite("passed tree reused")
            if not reused:
                if isinstance(required, FullSuite):
                    selection = required
                elif full:
                    selection = FullSuite("--full")
                elif mode is SuiteMode.GATE:
                    selection = FullSuite(f"{read_step_names().prose(mode.value)} runs all modules")
                else:
                    selection, ledger = select_targeted_modules(repo, tested_tree, modules, source=source)
                if isinstance(selection, FullSuite) and (mode is SuiteMode.GATE or full):
                    print(f"full suite: {selection.reason}", flush=True)
                if isinstance(selection, AffectedSelection):
                    selected_paths = set(selection.modules)
                    modules = [(suite, path) for suite, path in modules if path in selected_paths]
    module_progress = machine.module_progress if isinstance(machine, WholeMachine) else None

    def print_module_record(line: str) -> None:
        print(line, flush=True)
        if module_progress is not None:
            module_progress(line)

    if shared:
        print(f"Runner: {len(modules)} modules, memory governor {governor_gib:g} GiB", flush=True)
    else:
        print_module_record(f"Runner: {len(modules)} modules, whole machine, {os.cpu_count() or 1} CPUs")
    if isinstance(time_limit, gate_record.ReadGateTimeLimit):
        try:
            time_limit = gate_record.read_time_limit(
                os.cpu_count() or 1, [str(path.relative_to(repo)) for _, path in modules],
                max_running_jobs, mode is SuiteMode.TARGETED and not full)
        except conf.Unusable as error:
            raise GateRefused(str(error)) from error
    if isinstance(time_limit, gate_record.NoGateTimeLimit):
        print(f"Gate time limit disabled: {time_limit.reason}", flush=True)
    state_directory = gate_state_dir() if shared else gate_parent
    timings_path = state_directory / "module_seconds.json"
    timings = machine.module_seconds.copy() if isinstance(machine, WholeMachine) else read_measures(timings_path)
    cpu_path = state_directory / "module_cpu_seconds.json"
    cpu_measures = read_measures(cpu_path) if shared else {}
    run_cpu: dict[str, float] = {}
    types_state = gate_state_dir() if type_dirs and not shared else state_directory
    types_peaks_path = types_state / TYPE_PEAKS_FILE
    types_peaks = read_measures(types_peaks_path) if type_dirs else {}
    types_key = " ".join(type_dirs)
    module_peaks_path = state_directory / "module_peak_mib.json"
    module_peaks = read_measures(module_peaks_path) if shared or factor > 1 else {}
    queue_mib = type_check_reservation_mib(type_heap_mib, types_peaks.get(types_key, 0.0)) if shared and type_dirs else 0.0
    type_reservations = type_admission(machine, queue_mib, {
        module: type_check_reservation_mib(type_heap_mib, types_peaks.get(group.types_key, 0.0))
        for module, group in type_groups.items()})
    recorded_peaks = RecordedJobPeaks(module_peaks.copy(), type_reservations)
    slow_modules: list[str] = []
    history_path = state_directory / "module_history.json"
    history = read_history(history_path) if shared else {}
    pending = deque(GateJobRequest(suite, path, test_module_name(repo, suite, path))
                    for suite, path in (module_order(modules, timings, repo) if not reused else []))
    if imports:
        suite, name = IMPORT_CHECK_JOB
        pending.append(GateJobRequest(suite, repo / name, name, GateJobKind.IMPORT_CHECK))
    running: list[RunningGateJob] = []
    results: list[GateJobResult] = []
    executions: list[GateJobResult] = []
    job_started = False
    first_runs: dict[tuple[str, str], GateJobResult] = {}
    memory_reruns: dict[tuple[str, str], int] = {}
    rerunning = False
    # Fail fast (List 2714): a module that fails stops new starts; it runs again alone, and a second failure ends
    # the run. The modules that did not start wait in fast_held while the failed modules run again.
    fast_failed = False
    fast_held: list[GateJobRequest] = []
    suite_started: dict[str, float] = {}
    suite_finished: dict[str, float] = {}
    admission = SampledRSSAdmission(governor_gib * 1024) if shared else None
    if factor > 1:
        admission = SampledRSSAdmission(whole_machine_memory_mib())
    next_box_memory_sample_at = 0.0
    largest_module_peak_mib = 0.0
    largest_module = ""
    starting_load = one_minute_load()
    maximum_load = starting_load
    python = os.environ.get("GATE_PYTHON", str(python_shim(repo)))
    reason = selection.reason if isinstance(selection, FullSuite) and not reused else ""
    elapsed = 0.0
    time_limit_report = ""
    if isinstance(tested_tree, CleanTestTree):
        sha, branch = tested_tree.commit, tested_tree.branch
    else:
        try:
            sha, branch = checked_git(repo, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").splitlines()
        except Exception as error:
            gate_record.report_not_written(error)
            sha = branch = ""
    journal = GateFolderJournal(sha, branch, mode.value)
    began = time.monotonic()
    started_at = time.time()
    initial_hold_seconds = hold.seconds if hold is not None else 0.0

    def can_retry_memory_stop(result: GateJobResult) -> bool:
        return (result.memory_stopped and result.returncode != 0 and not result.tripwire_tripped
                and memory_reruns.get((result.suite, result.module), 0) < memory_stop_reruns)

    # An affected selection with no module runs no test, so the run is not a pass.
    no_tests = isinstance(selection, AffectedSelection) and not selection.modules and not reused
    notice = no_tests_notice(selection, module_count) if no_tests and isinstance(selection, AffectedSelection) else ""

    def record(status: int, aborted: bool) -> None:
        with cancellation.defer_cleanup_signals():
            end = gate_run_end(status, tests_ran=not no_tests)
            if ledger is None or admission is None or isinstance(selection, NamedModules) or (
                    aborted and not job_started and end != "sigterm"):
                if not isinstance(journal.start, GateFolderAllocation):
                    gate_record.write_gate_folder_event(gate_folder_end(journal.start, end))
            else:
                waited = hold.waited_s() if hold is not None else 0.0
                wall_s = time.monotonic() - began - (waited - initial_hold_seconds) if aborted else elapsed
                record_gate_run(ledger, executions, results, suite_started, suite_finished, started_at=started_at,
                                wall_s=wall_s, hold_wait_s=waited, selection=selection, reused=reused,
                                reason=notice or reason, status=status, max_jobs=max_running_jobs,
                                peak_mib=admission.peak_mib, cap_mib=admission.governor_mib, aborted=aborted, mode=mode,
                                folder_start=journal.start, tests_ran=not no_tests)
            journal.end_write_finished = True

    def suite_result() -> GateRun:
        coverage = ModuleCoverage.COMPLETE if len(modules) == module_count else ModuleCoverage.SUBSET
        return GateSuiteRun(tuple(joined_type_results(results)), elapsed, admission.peak_mib if admission is not None else 0.0,
                            reused, isinstance(selection, (AffectedSelection, SelectedModules)), tuple(executions),
                            time_limit_report, coverage=coverage, max_jobs=max_running_jobs)

    @contextmanager
    def record_suite() -> Generator[None, None, None]:
        nonlocal elapsed
        token = _ACTIVE_GATE_FOLDER_JOURNAL.set(journal)
        try:
            yield
            waited = hold.seconds if hold is not None else 0.0
            elapsed = time.monotonic() - began - (waited - initial_hold_seconds)
            status = int(not suite_result().passed)
            record(status, aborted=False)
        except BaseException:
            if not journal.end_write_finished and not isinstance(journal.start, GateFolderAllocation):
                record(1, aborted=True)
            raise
        finally:
            _ACTIVE_GATE_FOLDER_JOURNAL.reset(token)

    folder_tool = "g" if mode is SuiteMode.GATE else "t"
    module_number = 0
    hold_check = hold if hold is not None else NoBuildHoldCheck()
    cpu_pool_scope = _shared_cpu_pool if source == "checkpoint" else shared_cpu_pool
    plan = admission_client.caller_step_plan()
    if isinstance(plan, admission_records.NoStepPlan):
        plan = admission_records.StepPlan(1, 1)
    box_gate = isinstance(suite_location, GateBoxParent)
    # A custom box root can differ from its memory mount. Pass its checked boundary to the modules.
    gate_info = gate_parent.stat() if box_gate and build_folders.gate_module_mount(gate_parent) != gate_parent else None
    with ((build_folders.use_gate_publication_root(gate_parent) if box_gate else nullcontext()),
          # The box account owns the box's host record, so a nested test box keeps its own record.
          (build_folders.use_box_publication_home(Path.home()) if box_gate else nullcontext()),
          (build_folders.use_guest_publication_home(suite_location.account_home)
           if isinstance(suite_location, MacLinuxGuestGateParent) else nullcontext()),
          (build_folders.verified_guest_removal_root(gate_parent, (gate_info.st_dev, gate_info.st_ino))
           if gate_info is not None else nullcontext()),
          (gate_recovery(repo) if shared else private_gate_recovery(repo, gate_parent)) as recovery, record_suite(),
          gate_temporary(recovery, folder_tool, gate_parent) as temporary,
          ExitStack() as module_folders,
          admission_client.declared_step(plan),
          (nullcontext(local_grant.suite_place()) if placed else
           gate_reservation(repo, temporary, hold_check, type_dirs=type_dirs, mode=mode) if needs_shared_slots
           else nullcontext(None)) as reservation,
          (cpu_pool_scope() if needs_shared_slots else nullcontext(NoSharedCPU())) as cpu_pool):
        queued = placed or under_parent or (reservation is not None and isinstance(reservation.reservation, HeldReservation))
        container = queued and sys.platform == "linux" and _on_local_gate_host()
        scope_prefix = suite_scope_prefix() if needs_shared_slots and not container else []
        # The wall time and the time limit start here, after the queue admits the gate.
        began = time.monotonic()
        started_at = datetime.now(UTC).timestamp()
        deadline = began + time_limit.seconds if isinstance(time_limit, gate_record.GateTimeLimit) else float("inf")
        initial_hold_seconds = hold.seconds if hold is not None else 0.0
        environment = {**os.environ, "TMPDIR": str(temporary), "BUILDLOG_CALLER": mode.value}
        if not shared and isinstance(suite_location, (GateBoxParent, MacLinuxGuestGateParent)):
            environment[GUEST_GATE_PARENT_PID] = str(os.getpid())
        if placed:
            for name in ("BUILDLOG_PLACEMENT_FILE", "BUILDLOG_PLACEMENT_EPISODE", "BUILDLOG_PLACEMENT_SIDECAR"):
                _ = environment.pop(name, None)
            local_grant.mark_children(environment)
        elif reservation is not None:
            environment = reservation.child_environment(environment)
        _ = environment.pop("PYTHONPATH", None)
        compile_bytecode(repo)
        # A prefix hides the bytecode beside each source and the compiled standard library.
        _ = environment.pop("PYTHONPYCACHEPREFIX", None)
        types_python = typecheck_python() if type_dirs else ""
        types_suite, types_module = gate_record.TYPE_CHECK_JOB
        if isinstance(types_python, Path):
            # Shared gates keep folder order for groups without times.
            ordered_groups = (sorted(type_groups, key=lambda name: -timings.get(f"{types_suite}/{name}", 0.0))
                              if shared else type_group_order(repo, type_groups, timings))
            pending.extendleft(GateJobRequest(types_suite, repo / "scripts" / types_suite / module,
                                             module, GateJobKind.TYPE_CHECK) for module in reversed(ordered_groups))
            if not type_groups:
                result = GateJobResult(types_suite, types_module, 0, 0.0, "No Python files in the type directories",
                                       kind=GateJobKind.TYPE_CHECK, times=gate_record.TimingNotApplicable())
                results.append(result)
                executions.append(result)
        elif types_python:
            result = GateJobResult(types_suite, types_module, 1, 0.0, types_python,
                                   kind=GateJobKind.TYPE_CHECK, times=gate_record.TimingNotApplicable())
            results.append(result)
            executions.append(result)
        requests = {(job.kind, job.suite, job.module): job for job in pending}
        progress_total = len(pending)
        progress_done = 0
        def publish_progress() -> None:
            if progress_total and reservation is not None:
                progress_profile.publish_counter(reservation.sidecar,
                    progress_profile.ProgressCounter("suites:1", progress_done, progress_total))

        publish_progress()
        try:
            with cancellation.deferred_stops():
                while pending or running:
                    cancellation.check()
                    for job in running[:]:
                        cancellation.check()
                        reap_gate_job(job)
                        status = job.process.returncode
                        if status is None and not job.killed_for and time.monotonic() - job.started >= module_time_limit_s:
                            job.killed_for = f"killed: still running after {module_time_limit_s:g} s, the module time limit"
                            print(f"{job.suite}/{job.module} {job.killed_for}", flush=True)
                            stop_gate_jobs([job])
                            status = job.process.returncode
                        if status is None:
                            continue
                        if rerunning and not time_limit_report:
                            hold_seconds_now = hold.waited_s() - initial_hold_seconds if hold is not None else 0.0
                            if time.monotonic() >= deadline + hold_seconds_now:
                                # Keep the job for the time limit report below.
                                break
                        try:
                            result = finish_gate_job(job, status)
                            executions.append(result)
                        finally:
                            if isinstance(job.cpu_slot, SharedCPUSlot):
                                job.cpu_slot.release()
                        running.remove(job)
                        if admission is not None:
                            admission.release(job.process.pid)
                        if shared and result.memory_stopped:
                            tell_memory_stop(repo, job, governor_gib, mode, can_retry_memory_stop(result))
                        if not shared and result.returncode and job.kind is not GateJobKind.TYPE_CHECK:
                            print(f"--- {result.suite}/{result.module} exit={result.returncode} ---\n"
                                  + indent_module_output(failure_log_tail(result.output))
                                  + "\n--- end module failure ---", flush=True)
                        if not shared and job.kind is not GateJobKind.TYPE_CHECK:
                            print_module_record(f"{result.suite}/{result.module} exit={result.returncode}"
                                                + f" seconds={result.seconds:.2f}"
                                                + (" stopped" if result.killed_for else ""))
                        cpu_key = f"{job.suite}/{result.module}"
                        run_cpu[cpu_key] = run_cpu.get(cpu_key, 0.0) + result.cpu_seconds
                        if status < 0 and not job.killed_for and not result.tripwire_tripped and hold is not None and not hold.admits():
                            executions[-1] = replace(result, restart="hold")
                            pending.appendleft(requests[(job.kind, job.suite, job.module)])
                            print(f"{job.suite}/{result.module}: stopped during a natedev hold; queued again", flush=True)
                            continue
                        progress_done += 1
                        publish_progress()
                        # A rerun of the failed tests only does not measure the whole module.
                        whole = isinstance(requests[(job.kind, job.suite, job.module)].tests, WholeModule)
                        if not job.killed_for and whole:
                            cpu_measures[cpu_key] = result.cpu_seconds
                            if job.kind is GateJobKind.TYPE_CHECK and not result.returncode:
                                timings[cpu_key] = result.seconds
                        if not job.killed_for and whole and job.peak_memory_mib:
                            if job.kind is GateJobKind.TYPE_CHECK:
                                types_peaks[type_groups[job.module].types_key] = job.peak_memory_mib
                            else:
                                module_peaks[f"{job.suite}/{result.module}"] = job.peak_memory_mib
                        if job.kind is GateJobKind.TEST_MODULE and not rerunning:
                            key, seconds = f"{job.suite}/{result.module}", result.seconds
                            past = history.get(key) or ([timings[key]] if key in timings else [])
                            if past and slower_than_recorded(seconds, statistics.median(past)):
                                slow_modules.append(f"{key} {seconds:.0f} s, median of the last {len(past)} runs "
                                                    + f"{statistics.median(past):.0f} s")
                            history[key] = [*past, seconds][-MODULE_HISTORY_RUNS:]
                            timings[key] = seconds
                        if rerunning:
                            first = first_runs[(result.suite, result.module)]
                            position = next(index for index, previous in enumerate(results)
                                            if (previous.suite, previous.module) == (result.suite, result.module)
                                            and previous.kind is result.kind)
                            results[position] = result
                            if result.returncode == 0:
                                print(f"Rerun alone: {result.suite}/{result.module} passed "
                                      + f"(first run exit {first.returncode}, {first.seconds:.2f} s)", flush=True)
                        else:
                            results.append(result)
                            if (fail_fast and job.kind is GateJobKind.TEST_MODULE and result.returncode
                                    and not job.killed_for and not result.tripwire_tripped):
                                fast_failed = True
                        if job.kind is GateJobKind.TEST_MODULE:
                            suite_finished[job.suite] = job.started + result.seconds
                    now = time.monotonic()
                    hold_seconds_now = hold.waited_s() - initial_hold_seconds if hold is not None else 0.0
                    if (pending or running) and now >= deadline + hold_seconds_now and not time_limit_report:
                        time_limit_report = stop_at_time_limit(
                            running, results, began + hold_seconds_now, deadline + hold_seconds_now)
                        if (time_limit_report and isinstance(time_limit, gate_record.GateTimeLimit)
                                and isinstance(time_limit.history_factor, float)
                                and not isinstance(suite_location, GateBoxParent)):
                            _record_gate_time_stop(time_limit.history_factor, f"{mode.value} {sha[:12]}".rstrip())
                        reason = "time limit"
                        for request in pending:
                            result = GateJobResult(request.suite, request.module, 124, 0,
                                                   "did not start before the time limit", time_limit_report, kind=request.kind)
                            position = next((i for i, previous in enumerate(results)
                                             if (previous.kind, previous.suite, previous.module)
                                             == (result.kind, result.suite, result.module)), len(results))
                            if position == len(results):
                                results.append(result)
                            elif report_pending_jobs:
                                print(f"--- {result.suite}/{result.module} rerun alone exit=124 ---\n"
                                      + indent_module_output(result.output), flush=True)
                            executions.append(result)
                        pending.clear()
                    if ((admission is not None and admission.sample_due(now))
                            or (admission is None and (type_groups or isinstance(box_memory_stop, BoxModuleMemoryStop))
                                and running and now >= next_box_memory_sample_at)):
                        sampled_jobs = (running if admission is not None else [job for job in running
                                        if job.kind is GateJobKind.TYPE_CHECK
                                        or isinstance(box_memory_stop, BoxModuleMemoryStop)])
                        roots = {job.process.pid for job in sampled_jobs}
                        if admission is not None:
                            if shared:
                                maximum_load = max(maximum_load, one_minute_load())
                            roots.add(os.getpid())
                        sample = process_memory_mib(roots) if roots else {}
                        sampled_at = time.monotonic()
                        if admission is not None:
                            admission.observe(sampled_at, sample.get(os.getpid(), 0.0),
                                              {job.process.pid: sample.get(job.process.pid, 0.0) for job in running})
                            if reservation is not None:
                                reservation.observe(int(admission.peak_mib * (1 << 20)), int(admission.latest_mib * (1 << 20)))
                        else:
                            next_box_memory_sample_at = sampled_at + MEMORY_SAMPLE_SECONDS
                        for job in sampled_jobs:
                            cancellation.check()
                            measured = sample.get(job.process.pid, 0.0)
                            job.peak_memory_mib = max(job.peak_memory_mib, measured)
                            if job.kind is GateJobKind.TEST_MODULE and measured > largest_module_peak_mib:
                                largest_module_peak_mib = measured
                                largest_module = f"{job.suite}/{job.module}"
                            if (job.kind is not GateJobKind.TYPE_CHECK and not job.killed_for
                                    and (shared or isinstance(box_memory_stop, BoxModuleMemoryStop))
                                    and measured > module_memory_limit_mib):
                                job.memory_stopped = True
                                job.killed_for = (f"killed: peak memory {job.peak_memory_mib / 1024:.3f} GiB "
                                                  f"exceeds {module_memory_limit_text}")
                                print(f"{job.suite}/{job.module} {job.killed_for}", flush=True)
                                stop_gate_jobs([job])
                    while (pending and len(running) < max_running_jobs and (not rerunning or not running)
                           and not (fast_failed and not rerunning)):
                        cancellation.check()
                        index = type_reservations.next_index(pending, running)
                        if index is None:
                            break
                        request = pending[index]
                        reservation_mib = recorded_peaks.reservation_mib(request)
                        if factor > 1 and not recorded_peaks.modules_mib and request.kind is not GateJobKind.TYPE_CHECK:
                            reservation_mib *= MEMORY_PEAK_MARGIN
                        if admission is not None:
                            if not shared and running:
                                # MemAvailable already excludes the memory in use. The governor subtracts it again.
                                admission.governor_mib = admission.latest_mib + whole_machine_memory_mib()
                            if not admission.admits(reservation_mib):
                                break
                        if hold is not None and not hold.admits():
                            if not running:
                                cancellation.interruptible(hold.wait_until_free)
                            break
                        if isinstance(cpu_pool, SharedCPUPool):
                            slot = cpu_pool.try_acquire()
                            if isinstance(slot, WaitingForCPU):
                                if running:
                                    break
                                cpu_pool.deadline = deadline + hold_seconds_now
                                try:
                                    slot = cancellation.interruptible(cpu_pool.acquire)
                                except TimeoutError:
                                    break
                                if hold is not None and not hold.admits():
                                    slot.release()
                                    cancellation.interruptible(hold.wait_until_free)
                                    break
                        else:
                            slot = cpu_pool
                        del pending[index]
                        suite, path = request.suite, request.path
                        folder_cleanup = ExitStack()
                        _ = module_folders.callback(folder_cleanup.close)
                        # Each attempt gets a short name in this gate's private folder.
                        module_number += 1
                        module_folder = build_folders.BuildFolderSpec(
                            kind="tool", parent=temporary, purpose=f"m{module_number:04x}", suffix_length=0)
                        allocation = (container_module_folder(recovery, module_folder)
                                      if container and request.kind is GateJobKind.TEST_MODULE
                                      else build_folders.temporary_build_folder(module_folder))
                        root = folder_cleanup.enter_context(allocation)
                        log = root / "output.log"
                        job_environment = ({**environment, "TMPDIR": str(root)} if request.kind is GateJobKind.TYPE_CHECK
                                           else test_module_environment(root, environment))
                        if request.kind is GateJobKind.TYPE_CHECK:
                            _ = job_environment.pop("BUILDLOG_LIVE_MEMORY_TRIPWIRE", None)
                            node_options = job_environment.get("NODE_OPTIONS", "")
                            job_environment["NODE_OPTIONS"] = f"{node_options} --max-old-space-size={type_heap_mib}".strip()
                            argv = [os.environ.get("GATE_BASEDPYRIGHT", "basedpyright"), "--pythonpath",
                                    str(types_python), *type_groups[request.module].directories]
                        elif request.kind is GateJobKind.IMPORT_CHECK:
                            argv = [*scope_prefix, python, "-IB", "-c", IMPORT_BATCH, python, IMPORT_ONE, *imports]
                        else:
                            argv = [*scope_prefix, python, str(runner), str(path.parent), path.name,
                                    *(request.tests.names if isinstance(request.tests, FailedTests) else ())]
                        with cancellation.defer_cleanup_signals():
                            if request.kind is not GateJobKind.TEST_MODULE:
                                job = start_gate_job(suite, path, argv, repo, job_environment, log, kind=request.kind)
                            elif container:
                                job = start_gate_job(suite, path, argv, repo, job_environment, log, container=True)
                            else:
                                job = start_gate_job(suite, path, argv, repo, job_environment, log)
                            job.folder_cleanup = folder_cleanup
                            job.cpu_slot = slot
                            running.append(job)
                            if not shared:
                                print(f"Starting module: {job.suite}/{job.module}", flush=True)
                            job_started = True
                        if job.kind is GateJobKind.TEST_MODULE:
                            _ = suite_started.setdefault(suite, job.started)
                        if admission is not None:
                            admission.reserve(job.process.pid, reservation_mib)
                    if fast_failed and not running and (not pending if rerunning else not rerun_failed_modules):
                        fast_failed = False
                        red = sorted(f"{result.suite}/{result.module}" for result in results
                                     if result.kind is GateJobKind.TEST_MODULE and result.returncode)
                        if red:
                            fast_held.extend(pending)
                            pending.clear()
                            print(f"Fail fast: {', '.join(red)} failed; {len(fast_held)} modules did not start",
                                  flush=True)
                        else:
                            rerunning = False
                            pending.extend(fast_held)
                        fast_held.clear()
                    if (rerun_failed_modules and not time_limit_report and (not pending or fast_failed)
                            and not running and not (fast_failed and rerunning)):
                        if fast_failed:
                            fast_held.extend(pending)
                            pending.clear()
                        failed = [] if rerunning else [result for result in results
                                  if result.kind is GateJobKind.TEST_MODULE and result.returncode and not result.killed_for
                                  and not result.tripwire_tripped and (result.suite, result.module) not in first_runs]
                        if len(failed) > rerun_limit:
                            print(f"{len(failed)} modules failed; this is a real breakage, not load; no ordinary reruns", flush=True)
                            failed = []
                        memory_failed = [result for result in results if can_retry_memory_stop(result)]
                        for result in memory_failed:
                            key = (result.suite, result.module)
                            memory_reruns[key] = memory_reruns.get(key, 0) + 1
                        rerunning = True
                        for result in failed:
                            request_key = (result.kind, result.suite, result.module)
                            requests[request_key] = replace(requests[request_key], tests=rerun_scope(result))
                        for result in [*failed, *memory_failed]:
                            _ = first_runs.setdefault((result.suite, result.module), result)
                            pending.append(requests[(result.kind, result.suite, result.module)])
                        if pending and reservation is not None:
                            progress_total = 0
                            progress_profile.clear_counter(reservation.sidecar)
                    if running or pending:
                        time.sleep(0.05)
        finally:
            # Reap this runner's groups before the gate folder cleanup.
            with cancellation.defer_cleanup_signals():
                stop_gate_jobs(running)
                with cancellation.deferred_stops():
                    for job in running:
                        cancellation.check()
                        job.output.close()
                        if isinstance(job.cpu_slot, SharedCPUSlot):
                            job.cpu_slot.release()
            if type_groups:
                save_measures(types_peaks_path, types_peaks)
            if shared and not named:
                save_measures(timings_path, timings)
                save_measures(cpu_path, cpu_measures)
                save_measures(module_peaks_path, module_peaks)
                save_measures(history_path, history)
        if reservation is not None:
            reservation.status = int(any(result.returncode for result in results))
    hold_seconds = hold.seconds if hold is not None else 0.0
    run = suite_result()
    peak_mib = run.peak_memory_mib
    ending_load = one_minute_load()
    maximum_load = max(maximum_load, ending_load)
    for suite in suites:
        if reused:
            print(f"{suite}: OK reused", flush=True)
            continue
        suite_results = [result for result in results
                         if result.kind is GateJobKind.TEST_MODULE and result.suite == suite]
        if suite in suite_started:
            failed = any(module.returncode for module in suite_results)
            print(f"{suite}: {'RED' if failed else 'OK'} {suite_finished[suite] - suite_started[suite]:.2f}s", flush=True)
        elif report_pending_jobs and suite_results:
            print(f"{suite}: RED (did not start)", flush=True)
        else:
            print(f"{suite}: skipped (not affected)", flush=True)
            continue
        for module in suite_results:
            key = (suite, module.module)
            first = first_runs.get(key)
            if report_pending_jobs and first is module:
                first = None
            if first is not None:
                label = "passed on rerun alone; first run" if module.returncode == 0 else "first run"
                print(f"--- {suite}/{module.module} {label} exit={first.returncode} ---\n"
                      + indent_module_output(first.output), flush=True)
            if module.returncode:
                label = "rerun alone " if first is not None else ""
                print(f"--- {suite}/{module.module} {label}exit={module.returncode} ---\n"
                      + indent_module_output(module.output), flush=True)
    for result in run.jobs:
        if result.kind is GateJobKind.TYPE_CHECK:
            if not shared:
                print_module_record(f"{result.suite}/{result.module} exit={result.returncode} seconds={result.seconds:.2f}")
            print(f"basedpyright: {'RED' if result.returncode else 'OK'}\n"
                  + indent_module_output(result.output), flush=True)
        elif shared and result.kind is GateJobKind.IMPORT_CHECK and result.returncode:
            print(f"--- {result.suite}/{result.module} exit={result.returncode} ---\n"
                  + indent_module_output(result.output), flush=True)
    for slow in slow_modules:
        print(f"Slow module: {slow} ({SLOW_MODULE_FACTOR:g}x or more)", flush=True)
    if hold_seconds > 0:
        print(f"Gate hold wait: {hold_seconds:.2f}s (excluded from Gate tests)", flush=True)
    full_reason = f"; full suite: {reason}" if reason else ""
    print(f"Gate tests: {elapsed:.2f}s; at most {max_running_jobs} modules at once; "
          + f"peak memory: {peak_mib / 1024:.3f} GiB (sampled memory){full_reason}", flush=True)
    print(f"Largest module peak: {largest_module_peak_mib / 1024:.3f} GiB (sampled memory); module: {largest_module or '(not sampled)'}", flush=True)
    most_cpu = sorted(run_cpu, key=lambda key: (-run_cpu[key], key))[:3]
    cpu_jobs = ", ".join(f"{run_cpu[key]:.2f} s {key}" for key in most_cpu) or "(none)"
    print(f"Most CPU: {cpu_jobs}; total {sum(run_cpu.values()):.2f} s", flush=True)
    print(f"One-minute load: start={starting_load:.2f} max={maximum_load:.2f} end={ending_load:.2f}", flush=True)
    if run.passed and no_tests:
        # run_gate_command prints the notice as the last line, where a reader of the result looks.
        _NO_TESTS_NOTICE.get().append(notice)
    elif run.passed and not reused and ledger is not None and isinstance(selection, (AffectedSelection, FullSuite)):
        pending_pass = PendingTestPass(ledger, selection, discovered, required)
        routed = routed_gate_tree(repo)
        if isinstance(routed, RoutedGateTree):
            routed.pending_pass = pending_pass
        else:
            pending_pass.publish_local()
    return run


def promotion_edit_conflict(repo: Path, target: str, waiting: str = "") -> str:
    """Name overlapping edits that differ from the target.

    Files that the pathspec `waiting` names hold waiting rows; the move keeps them.
    """
    environment = dict(os.environ)
    _ = environment.pop("GIT_INDEX_FILE", None)
    environment["GIT_OPTIONAL_LOCKS"] = "0"

    def paths(*arguments: str, index: str = "") -> set[str]:
        found = subprocess.run(["git", *arguments], cwd=repo, capture_output=True, check=True,
                               env={**environment, **({"GIT_INDEX_FILE": index} if index else {})}).stdout
        return set(os.fsdecode(found).split("\0")) - {""}

    diff = ("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z")

    try:
        staged = paths(*diff, "--cached", "HEAD", "--")
        kept = paths(*diff, "HEAD", "--", waiting) if waiting else set[str]()
        promoted = paths(*diff, "HEAD", target, "--")
        # A fresh index exposes edits hidden by the live index flags.
        with tempfile.TemporaryDirectory(prefix="promotion-index-") as temporary:
            index = str(Path(temporary) / "index")
            _ = paths("read-tree", "HEAD", index=index)
            files = paths(*diff, "HEAD", "--", index=index)
        conflicts = ((staged | files) & promoted) - kept
        different_index = (staged & paths(*diff, "--cached", target, "--")
                           if staged & conflicts else set[str]())
        conflicts.difference_update({relative for relative in (conflicts - different_index).intersection(SETTINGS_PATHS)
                                     if replay_settings_json(repo, "HEAD", target, relative)})
        conflicts.difference_update(matching_worktree_entries(repo, target, conflicts - different_index))
        if conflicts:
            return "promotion refused: tracked edits overlap promotion: " + "; ".join(
                json.dumps(path) for path in sorted(conflicts))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return "promotion refused: tracked edit check failed: " + str(error)
    return ""


def live_file_refusal(repo: Path, target: str) -> str:
    """Report all conflicts between the incoming tree and enrolled live files."""
    from scripts.production.production_doc import ProductionPathsError, live_file_conflicts

    try:
        conflicts = live_file_conflicts(repo, target)
    except ProductionPathsError as error:
        return f"cannot verify live files: {error}"
    if conflicts:
        return "incoming tree conflicts with live production files\n" + "\n".join(map(str, conflicts))
    return ""


def live_state_refusal(tree: Path, target: str) -> str:
    """Check that the target code can read live state."""
    settings = tree / "config" / "gate.conf"
    if not settings.exists():
        return ""
    # A target tree from before these checks names none.
    config = conf.read(settings)
    if "live_state_checks" not in config.values():
        return ""
    try:
        checks = config.words("live_state_checks")
        seconds = config.whole("live_state_check_seconds")
    except conf.Unusable as error:
        return f"promotion refused: live state check settings: {error}"
    environment = {**os.environ, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
    for module in checks:
        if not (tree / Path(*module.split("."))).with_suffix(".py").exists():
            return f"promotion refused: live_state_checks names {module}, absent from {target}"
        try:
            result = subprocess.run([sys.executable, "-m", module, "state-check"], cwd=tree, env=environment,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=seconds, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            return f"promotion refused: {module} state-check failed to run: {error}"
        if result.returncode:
            detail = "; ".join(failure_detail(result, lines=1).splitlines())
            return (f"promotion refused: {target} cannot read live state: {module}: {detail}; "
                    "run its conversion before the land")
    return ""


class PromotionExportFailed(GateRefused):
    """The target commit could not be exported for the promotion checks."""


def export_tree(repo: Path, revision: str, directory: Path) -> None:
    """Write the files of one commit into a folder."""
    archive = subprocess.run(["git", "archive", "--format=tar", revision], cwd=repo,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout
    _ = subprocess.run(["tar", "-x", "-C", str(directory)], input=archive,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def check_promotion(repo: Path, target: str) -> None:
    """Check the exported target before main moves."""
    with tempfile.TemporaryDirectory(prefix="promotion-state-") as temporary:
        tree = Path(temporary)
        try:
            export_tree(repo, target, tree)
        except (OSError, subprocess.SubprocessError) as error:
            raise PromotionExportFailed(f"promotion refused: could not export {target}: {error}") from error
        if refusal := live_state_refusal(tree, target):
            raise GateRefused(refusal)


@dataclass(frozen=True)
class RecordedPush:
    """The gate's exact local commit and the source and base that produced it."""

    base: str
    commit: str
    source_commit: str


@dataclass(frozen=True)
class NoRecordedPush:
    pass


def push_record_path(repo: Path, operation: str, source: str) -> Path:
    from scripts.production import land_runs
    selected = os.environ.get("GATE_PASSED_DIR")
    directory = land_runs.default_state_dir() if selected is None else Path(selected).expanduser()
    identity = json.dumps([str(repo.resolve()), operation, source]).encode()
    return directory / "push-recovery" / (hashlib.sha256(identity).hexdigest() + ".json")


def promotion_record_path(repo: Path, branch: str, tip: str) -> Path:
    return push_record_path(repo, "promotion", f"{branch}:{tip}")


def promotion_retry_record(source: Path, main: Path, branch: str, tip: str) -> RecordedPush | NoRecordedPush:
    """Find the receipt for the local tip in either checkout."""
    for checkout in dict.fromkeys((source, main)):
        for path in (promotion_record_path(checkout, branch, tip), push_record_path(checkout, "promotion", branch)):
            record = read_push_record(path)
            if isinstance(record, RecordedPush) and record.commit == tip and record.source_commit == tip:
                return record
    return NoRecordedPush()


def read_push_record(path: Path) -> RecordedPush | NoRecordedPush:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoRecordedPush()
    except (OSError, ValueError) as error:
        raise GateRefused(f"push recovery record {path}: {error}") from error
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        hashes = [fields.get(key) for key in ("base", "commit", "source_commit")]
        if all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{40,64}", item) for item in hashes):
            return RecordedPush(*(cast(str, item) for item in hashes))
    raise GateRefused(f"invalid push recovery record: {path}")


def write_push_record(path: Path, record: RecordedPush) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish one complete record before changing refs or attempting a push.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump({"base": record.base, "commit": record.commit,
                       "source_commit": record.source_commit}, output)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def checkpoint_retry_record(repo: Path, origin: str, checkpoint: str, head: str, *,
                            legacy: Path | None = None) -> RecordedPush | NoRecordedPush:
    """Trust only this checkpoint's recorded merge, with its original parents."""
    record = read_push_record(push_record_path(repo, "checkpoint", origin + ":" + checkpoint))
    if isinstance(record, NoRecordedPush) and legacy is not None:
        record = read_push_record(push_record_path(legacy, "checkpoint", origin + ":" + checkpoint))
    if isinstance(record, NoRecordedPush) or head != record.commit or record.source_commit != checkpoint:
        return NoRecordedPush()
    if checked_git(repo, "rev-parse", origin) == head:
        return NoRecordedPush()
    parents = checked_git(repo, "rev-list", "--parents", "-n", "1", head).split()
    return record if parents == [record.commit, record.base, checkpoint] else NoRecordedPush()


def promote(args: GateArguments, *, release_lock_wait_s: float = RELEASE_LOCK_WAIT_S,
            release_lock_poll_s: float = 0.2) -> None:
    from scripts.lib import land_main, main_push_lock, waiting_rows
    from scripts.production import change_review, promotion
    from scripts.production.checkpoint_gate import Stop

    main_repo = Path(str(args.main_repo)).expanduser().resolve()
    source = Path(args.repo).expanduser().resolve() if args.enrolled else main_repo
    hold = BuildHoldWait()
    hold.wait_until_free()
    wait_for_release_lock(release_lock_wait_s, release_lock_poll_s)
    if checked_git(main_repo, "branch", "--show-current") != "main":
        raise GateRefused("promotion checkout must be on main")
    hold.wait_until_free()
    with main_push_lock.main_push_lock(source):
        fetch_branches(source, "main", args.merge_branch)
        head = checked_git(source, "rev-parse", "refs/heads/main")
        origin = checked_git(source, "rev-parse", "origin/main")
        target = checked_git(source, "rev-parse", f"origin/{args.merge_branch}")
        if head != origin:
            record = promotion_retry_record(source, main_repo, args.merge_branch, head)
            if (isinstance(record, NoRecordedPush)
                    or git(source, "merge-base", "--is-ancestor", origin, head).returncode
                    or git(source, "merge-base", "--is-ancestor", head, target).returncode):
                raise GateRefused("main HEAD differs from origin/main")
        if git(source, "merge-base", "--is-ancestor", origin, target).returncode:
            raise GateRefused("main is not an ancestor of the merge branch")
        if refusal := live_file_refusal(source, target):
            raise GateRefused(refusal)
        if conflict := promotion_edit_conflict(main_repo, target, waiting_rows.WAITING_PATHS):
            raise GateRefused(conflict)
        check_promotion(source, target)

        def install(approved: promotion.ApprovedPromotion) -> None:
            from scripts.lib import land_main
            def advance() -> None:
                # Save the receipt before the ref update. A retry can verify the local tip.
                path = promotion_record_path(source, args.merge_branch, approved.sha)
                if not create_text_atomic(path, json.dumps({"base": origin, "commit": approved.sha, "source_commit": approved.sha})):
                    existing = read_push_record(path)
                    if not isinstance(existing, RecordedPush) or existing.commit != approved.sha or existing.source_commit != approved.sha:
                        raise GateRefused(f"promotion receipt changed: {path}")
                try:
                    approved.install(main_repo, head)
                except (OSError, UnicodeError) as error:
                    raise GateRefused(f"promotion refused: {' '.join(str(error).split())}") from error

            landed = approved.land(source, installation=promotion.MainInstallation(main_repo, advance))
            print(land_main.hook_report(landed.hook), flush=True)

        try:
            if args.legacy_direct_main:
                _ = promotion.publish_legacy_main(source, target, install, change_review.production_doc(args.production))
            else:
                document = change_review.production_doc(args.production)
                _ = promotion.publish(promotion.CollectedCi(document), source, args.merge_branch, target, install)
        except (Stop, change_review.ChangeReviewError, land_main.LandError, ValueError) as error:
            raise GateRefused(str(error)) from error


@contextmanager
def hold_rollback_head(repo: Path, baseline: str, head: str) -> Generator[None]:
    """Prepare the ref change and commit it after the tree update."""
    operation = f"verify HEAD {baseline}" if head == baseline else f"update HEAD {baseline} {head}"
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as errors:
        with subprocess.Popen(["git", "update-ref", "-m", "gate rollback", "--stdin"], cwd=repo, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=errors, text=True,
                              errors="replace", pass_fds=COMMAND_LOCKS.get()) as transaction:
            input_stream = transaction.stdin
            assert input_stream is not None
            output = cast(TextIO, transaction.stdout)

            def reply(commands: str) -> str:
                with suppress(BrokenPipeError):
                    _ = input_stream.write(commands + "\n")
                    input_stream.flush()
                return output.readline()

            action = "prepare"
            try:
                response = reply("start")
                if response == "start: ok\n":
                    response = reply(f"{operation}\nprepare")
                if response == "prepare: ok\n":
                    try:
                        yield
                    except BaseException as error:
                        aborted = reply("abort")
                        if aborted != "abort: ok\n":
                            error.add_note(f"Git did not confirm the rollback abort. {aborted.strip()}")
                        raise
                    action = "commit"
                    response = reply("commit")
                    if response == "commit: ok\n":
                        return
            finally:
                # Git aborts an open transaction at EOF.
                with suppress(BrokenPipeError):
                    input_stream.close()
            response = (response + output.read()).strip()
        _ = errors.seek(0)
        detail = "\n".join(part for part in (response, errors.read().strip()) if part)
    raise rollback_failure(repo, head, f"cannot {action} the rollback ref transaction: {detail}")


def rollback_failure(repo: Path, merged: str, detail: str) -> GateRefused:
    blocking = git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip()
    return GateRefused(f"merge NOT undone; merge commit {merged}; blocking files: {blocking or detail}; {detail}")


def restore_rollback_files(repo: Path, merged: str) -> None:
    staged = checked_git(repo, "diff", "--cached", merged, "--no-renames", "--name-only", "-z")
    dirty = checked_git(repo, "diff", "--no-renames", "--name-only", "-z")
    tracked = sorted(set(staged.split("\0") + dirty.split("\0")) - {""})
    if tracked:
        _ = checked_git(repo, "--literal-pathspecs", "restore", f"--source={merged}",
                        "--staged", "--worktree", "--", *tracked)


@contextmanager
def hold_checkout_code(mode: int) -> Generator[int]:
    """Use the lock that protects live checkout moves."""
    from scripts.lib import waiting_rows
    lock_path = waiting_rows.journal_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.open_lock_file(lock_path) as lock, file_lock.recorded(lock.fileno(), lock_path):
        fcntl.flock(lock, mode)
        yield lock.fileno()


def rollback_merge(repo: Path, baseline: str, *, checkpoint: str = "", recorded_merge: str = "",
                   recovery: GateRecovery | NoGateRecovery = NO_GATE_RECOVERY) -> None:
    with hold_checkout_code(fcntl.LOCK_EX):
        head = checked_git(repo, "rev-parse", "HEAD")
        if head not in (baseline, recorded_merge):
            if recorded_merge or (checkpoint and checked_git(repo, "rev-list", "--parents", "-n", "1", head).split()[1:]
                                  != [baseline, checkpoint]):
                raise GateRefused(f"rollback kept HEAD {head}: it differs from the gate merge")
        merged = recorded_merge or head
        # Keep the source tree in the record until the ref transaction ends.
        if head != baseline and isinstance(recovery, GateRecovery) and recovery.rollback_head != merged:
            recovery.rollback_head = merged
            recovery.save()
        with hold_rollback_head(repo, baseline, head):
            pending = git(repo, "rev-parse", "--verify", "MERGE_HEAD")
            if pending.returncode == 0:
                if pending.stdout.strip() != checkpoint or git(repo, "rev-parse", "--verify", "MERGE_AUTOSTASH").returncode == 0:
                    raise GateRefused("rollback kept the pending merge: the gate cannot undo it")
                restore_rollback_files(repo, merged)
            result = git(repo, "read-tree", "-m", "-u", merged, baseline)
            if result.returncode:
                # Remove tracked edits from the gate before Git tries the tree update again.
                restore_rollback_files(repo, merged)
                result = git(repo, "read-tree", "-m", "-u", merged, baseline)
            if result.returncode:
                raise rollback_failure(repo, merged, failure_detail(result))
            _ = checked_git(repo, "read-tree", "--reset", baseline)
            if pending.returncode == 0:
                _ = checked_git(repo, "merge", "--quit")


def notify_style(repo: Path, branch: str, tip: str) -> None:
    try:
        script = (os.environ.get("GATE_STYLE_SYNC") or shutil.which("style_sync.py")
                  or str(Path(__file__).resolve().parents[1] / "style/style_sync.py"))
        python = str(Path(__file__).resolve().parents[1] / "lib/py")
        _ = sys.stdout.flush()
        result = subprocess.run(
            [python, script, "notify", "--repo-dir", str(repo), "--branch", branch, "--tip", tip],
            capture_output=True, text=True, check=False, timeout=30, env=notice_environment(),
        )
        if result.returncode or result.stdout.strip() or result.stderr.strip():
            detail = failure_detail(result)
            print("style sync: " + detail.replace("\n", "; "), flush=True)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("style sync: " + str(error).replace("\n", "; "), flush=True)


# add_unit.commit_paths commits a production doc change on the merge branch and leaves its push to
# this gate (user, 2026-10-08: a push of its own starts CI). Its subjects start with this.
DOC_COMMIT_HEAD = "production("


def check_local_doc_commits(repo: Path, origin: str, merge_base: str) -> None:
    """Permit only production doc commits between the remote branch and the pre-merge tip."""
    if git(repo, "merge-base", "--is-ancestor", origin, merge_base).returncode:
        raise GateRefused("merge HEAD differs from origin merge branch")
    ahead = checked_git(repo, "log", "--format=%H %P%x09%s", f"{origin}..{merge_base}")
    for line in ahead.splitlines():
        hashes, _, subject = line.partition("\t")
        if len(hashes.split()) != 2 or not subject.startswith(DOC_COMMIT_HEAD):
            raise GateRefused(f"merge HEAD differs from origin merge branch: {hashes.split()[0][:12]} {subject}")
        print(f"Local doc commit goes out with this merge: {hashes.split()[0][:12]} {subject}", flush=True)


def merge_for_gate(repo: Path, checkpoint: str, message: str) -> str:
    with hold_checkout_code(fcntl.LOCK_EX):
        result = git(repo, "merge", "--no-overwrite-ignore", "--no-ff", "-m", message, checkpoint)
        if result.returncode:
            conflicts = git(repo, "diff", "--name-only", "--diff-filter=U").stdout.strip()
            raise GateRefused(f"merge failed; conflicts: {conflicts or '(none)'}; {result.stderr.strip()}")
        return checked_git(repo, "rev-parse", "HEAD")


def merge_checkpoint(args: GateArguments, target: GateTarget) -> int:
    from scripts.copies import copies
    from scripts.lib import land_main
    from scripts.production import behavior_check, change_review, promotion
    hold = BuildHoldWait()
    hold.wait_until_free()
    repo = Path(args.repo).expanduser().resolve()
    if checked_git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise GateRefused("merge checkout has uncommitted tracked changes")
    if checked_git(repo, "branch", "--show-current") != args.merge_branch:
        raise GateRefused("checkout is not on the merge branch")
    # List 2607: the record cut reads origin/main, so main is fresh before the first record write.
    fetch_branches(repo, args.merge_branch, args.unit_branch, "main")
    baseline = checked_git(repo, "rev-parse", "HEAD")
    checkpoint = checked_git(repo, "rev-parse", "--verify", "--end-of-options", f"{args.checkpoint}^{{commit}}")
    origin = f"origin/{args.merge_branch}"
    legacy = Path(args.main_repo).expanduser() if args.enrolled else None
    retry = checkpoint_retry_record(repo, origin, checkpoint, baseline, legacy=legacy)
    pre_merge = retry.base if isinstance(retry, RecordedPush) else baseline
    check_local_doc_commits(repo, origin, pre_merge)
    previous = checked_git(repo, "rev-parse", "--verify", "--end-of-options", f"{args.previous_checkpoint}^{{commit}}")
    if git(repo, "merge-base", "--is-ancestor", checkpoint, f"origin/{args.unit_branch}").returncode:
        raise GateRefused("checkpoint is not on origin unit branch")
    if git(repo, "merge-base", "--is-ancestor", previous, checkpoint).returncode:
        raise GateRefused("previous checkpoint is not an ancestor of checkpoint")
    production, review_list = change_review_list(args)
    try:
        commits = change_review.unit_commits(repo, checkpoint, previous, str(args.merge_branch))
    except change_review.ChangeReviewError as error:
        raise GateRefused(str(error)) from error
    if refused := change_review.missing(commits):
        raise GateRefused(f"{change_review.refusal_summary(refused)}. {change_review.HELD_NEXT_STEP}")
    from scripts.production import merge_records

    message = f"Merge {args.unit} {args.phase} ({args.checkpoint}) into {args.merge_branch}\n\n{args.body}"
    try:
        items = merge_records.delivery_items(repo, merge_records.DeliveryKind.MERGE, checkpoint, pre_merge,
                                             phase=str(args.phase), subject=message)
    except merge_records.MergeRecordRefused as error:
        raise GateRefused(str(error)) from error
    if len(items) == 1:
        trailer = f"{change_review.WORK_ITEM_TRAILER}: {items[0]}"
        if trailer not in message.splitlines():
            message += f"\n\n{trailer}"
    producer = change_review.unit_producer(args.unit)
    if review_list is not None:
        try:
            _ = change_review.publication_changes(commits, production, known_producer=producer)
        except (change_review.ChangeReviewError, OSError) as error:
            raise GateRefused(f"{error}: the staff record is read before the merge") from error
    preview = git(repo, "merge-tree", "--write-tree", "--name-only", baseline, checkpoint)
    if preview.returncode not in (0, 1) or not preview.stdout:
        raise GateRefused(f"cannot preview checkpoint merge: {failure_detail(preview)}")
    if refusal := live_file_refusal(repo, preview.stdout.splitlines()[0]):
        raise GateRefused(refusal)
    if args.legacy_direct_main:
        try:
            change = behavior_check.GitRange(repo, pre_merge, checkpoint).comparison_range()
            behavior_check.require_review(change)
        except (behavior_check.BehaviorCheckError, OSError) as error:
            raise GateRefused(str(error)) from error
    recovery = ACTIVE_GATE_RECOVERY.get()
    merged = ""
    if isinstance(recovery, GateRecovery):
        recovery.rollback = baseline
        recovery.rollback_head = merged
        recovery.rollback_source = checkpoint
        recovery.save()
    try:
        hold.wait_until_free()
        receipt = push_record_path(repo, "checkpoint", origin + ":" + checkpoint)
        merged = merge_for_gate(repo, checkpoint, message)
        if isinstance(recovery, GateRecovery):
            recovery.rollback_head = merged
            recovery.save()
        if isinstance(producer, str):
            change_review.record_merge_producer(change_review.KnownMergeProducer(merged, producer))
        if git(repo, "rev-parse", "--verify", "-q", f"{merged}^2").stdout.strip() != checkpoint:
            # A retry can leave HEAD on a commit that is not this merge; its hash must not go on the record.
            raise GateRefused(f"HEAD {merged[:10]} is not the merge of {checkpoint[:10]}; no delivery record was written")
        try:
            deliveries = merge_records.record_delivery(repo, merge_records.DeliveryKind.MERGE, checkpoint,
                f"{merged}^1", merged, str(args.merge_branch), phase=str(args.phase), subject=message)
        except merge_records.MergeRecordRefused as error:
            raise GateRefused(str(error)) from error
        item = admission_records.ItemRecord(deliveries[0].item, "DELIVERY_RECORD")
        if merged != baseline:
            write_push_record(receipt, RecordedPush(baseline, merged, checkpoint))
        previous_unit = os.environ.get(admission_records.BUILDLOG_UNIT)
        os.environ[admission_records.BUILDLOG_UNIT] = args.unit
        try:
            with (copies.export_item(item), admission_records.default_owner(args.unit),
                  gate_suite_target(args, repo, target) as assigned):
                suites = run_on_gate_target(assigned, lambda current: run_gate_suites(
                    repo, module_time_limit_s=float(args.module_time_limit_s), source="checkpoint", full=args.full,
                    gate_job=args.gate_job, target=current, daily_limit=daily_limit_scope(args.daily_limit_words)))
        finally:
            if previous_unit is None:
                _ = os.environ.pop(admission_records.BUILDLOG_UNIT, None)
            else:
                os.environ[admission_records.BUILDLOG_UNIT] = previous_unit
        if not suites.passed:
            if suites.time_limit_report:
                tell_time_limit(args.unit, repo, suites)
            raise GateRefused("RED: " + (suites.time_limit_report or "types or suites failed"))
        if checked_git(repo, "rev-parse", "HEAD") != merged:
            raise GateRefused(f"checkout changed after the gate selected {merged}")
        fetch_branches(repo, "main")
        if git(repo, "merge-base", "--is-ancestor", "origin/main", merged).returncode:
            raise GateRefused("origin/main is not an ancestor of the merge branch")
        hold.wait_until_free()
        if refusal := live_file_refusal(repo, merged):
            raise GateRefused(refusal)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as error:
        try:
            rollback_merge(repo, baseline, checkpoint=checkpoint, recorded_merge=merged, recovery=recovery)
            if isinstance(recovery, GateRecovery):
                recovery.rollback = ""
                recovery.save()
        except Exception as cleanup_error:
            if not isinstance(error, GatePlacementIncomplete):
                raise
            if isinstance(recovery, GateRecovery):
                recovery.rollback = baseline
            raise_gate_cleanup_failure(error, cleanup_error, "Merge cleanup")
        if isinstance(error, GatePlacementIncomplete):
            print("Merge undone. The merge was not pushed.", file=sys.stderr, flush=True)
            raise
        raise GateRefused(f"{error or type(error).__name__}; merge undone, not pushed") from error
    if isinstance(recovery, GateRecovery):
        recovery.rollback = ""
        recovery.save()
    if args.legacy_direct_main:
        from scripts.production.checkpoint_gate import Stop as ChangesStop
        try:
            promotion.add_changes(repo, change_review.production_doc(args.production), "main", merged)
        except ChangesStop as error:
            raise GateRefused(f"{error}; the merge is not pushed") from error
        try:
            _ = land_main.push_to_origin(repo, "main", checked_git)
        except Exception:
            # Opus read round 2, point 2: a push that the remote took before the error is on main, so its
            # entries stay. When origin cannot be read, they stay too: an entry off main shows "not on main".
            if reached_origin_main(repo, merged):
                print(f"change review: {merged[:change_review.SHORT]} may be on main; its entries stay", flush=True)
            else:
                for line in change_review.take_back_changes([merged], change_review.production_doc(args.production)):
                    print(line, flush=True)
            raise
        # List 2607 plan A: the count runs at the end of each push to main, and alerts the duty holder once.
        # The import is here: a verify target loads gate.py from a partial scripts tree without the change_review code.
        from scripts.production import change_record_alert
        change_record_alert.check(repo)
    else:
        from scripts.production.checkpoint_gate import Stop
        try:
            promotion.push_integration(repo, merged, args.merge_branch)
        except Stop as error:
            raise GateRefused(error.detail) from error
    notify_style(repo, str(args.merge_branch), merged)
    print(f"Pushed {args.merge_branch}: {checked_git(repo, 'rev-parse', '--short', merged)}", flush=True)
    if args.promote:
        promote(args)
    if review_list is not None:
        record_changes(repo, review_list, production, str(args.merge_branch),
                       known_producer=change_review.KnownMergeProducer(merged, producer)
                       if isinstance(producer, str) else producer)
    return 0


def gate_production(args: GateArguments) -> Path:
    """Resolve the publication checkout from the exact staff document."""
    from scripts.production import change_review, promotion, session_staff
    from scripts.production.production_doc import EnrolledPaths, LegacyProduction, Refusal, resolve_production_paths

    try:
        document = change_review.production_doc(args.production)
        paths = resolve_production_paths(document)
        merge = session_staff.production_merge_git(document, document.read_text(encoding="utf-8").splitlines())
        merge_branch = merge.branch
        if args.merge_branch != merge_branch:
            raise GateRefused(f"{document}: expected merge branch {merge_branch}")
        args.legacy_direct_main = isinstance(paths, LegacyProduction) and merge_branch == "main"
        if isinstance(paths, EnrolledPaths):
            if merge.folder != paths.integration:
                raise GateRefused(f"{document}: the integration checkout changed during the gate")
            if promotion.is_main_branch(merge_branch):
                raise GateRefused(f"{document}: main is not an integration branch")
            args.repo = str(paths.integration)
            args.main_repo = str(paths.main)
            args.enrolled = True
        return document
    except change_review.ChangeReviewError as error:
        raise GateRefused(f"{error}: the gate adds this merge's change-review rows to its list") from error
    except Refusal as error:
        raise GateRefused(str(error)) from error


def change_review_list(args: GateArguments, document: Path | None = None) -> tuple[Path, Path | None]:
    """The production whose merge this is, and the list its rows go to: --change-review, else its own.

    The production is --production, else the calling showrunner's. Rows always name their
    production, so --change-review needs --production too.
    """
    from scripts.production import change_review
    if args.change_review and not args.production:
        raise GateRefused("--change-review needs --production: every row's list names its production")
    try:
        production = document if document is not None else change_review.production_doc(str(args.production))
    except change_review.ChangeReviewError as error:
        raise GateRefused(f"{error}: the gate adds this merge's change-review rows to its list") from error
    if args.change_review:
        return production, Path(str(args.change_review)).expanduser()
    try:
        found = change_review.list_path(production)
    except OSError as error:
        raise GateRefused(f"production doc unreadable: {error}") from error
    if found is None:
        print("Change review: the production doc has no Change review line; no rows written", flush=True)
    return production, found


def record_changes(repo: Path, review_list: Path, production: Path, merge_branch: str, *,
                   known_producer: change_review.KnownMergeProducer | change_review.UnknownProducer | None = None) -> None:
    """Scan published merges after every promotion step succeeds."""
    from scripts.production import change_review
    if known_producer is None:
        known_producer = change_review.UNKNOWN_PRODUCER
    try:
        rows = change_review.list_ready(repo, production, merge_branch, review_list=review_list,
                                        known_producer=known_producer)
    except (change_review.ChangeReviewError, OSError) as error:
        raise GateRefused(f"change review list {review_list} not written: {error}") from error
    if rows:
        ids = [change_review.row_id(row) for row in rows]
        print(f"Change review: {len(rows)} row(s) added to {review_list}: "
              + (ids[0] if len(ids) == 1 else f"{ids[0]}–{ids[-1]}"), flush=True)
    for row in rows:
        print(f"Change review: {row}", flush=True)


def nightly_owner(args: GateArguments) -> str:
    from scripts.production import showrunners
    from scripts.production import staff
    from scripts.agents import remote
    from scripts.copies import copies
    from scripts.production import change_review, session_staff, unit_lookup
    try:
        doc = change_review.production_doc(args.production)
    except change_review.ChangeReviewError:
        matching: list[Path] = []
        record = staff.initial_snapshot()
        resolver = session_staff.RowResolver(record)
        for candidate in showrunners.timer_docs().values():
            row = record.by_doc(remote.local_machine(), candidate)
            if row is not None and resolver.merge_branch(row) == session_staff.Branch(args.merge_branch):
                matching.append(candidate)
        if len(matching) != 1:
            return copies.fallback_owner("nightly")
        doc = matching[0]
    return str(unit_lookup.doc_owner(doc, staff.snapshot()).id)


def nightly_owner_name(args: GateArguments) -> str:
    from scripts.production import staff
    owner = nightly_owner(args)
    row = staff.snapshot().by_id(staff.StaffId(owner))
    return row.name if row is not None else owner


def type_check_summaries(output: str) -> list[str]:
    return [line for line in output.splitlines()
            if re.fullmatch(r"\d+ errors?, \d+ warnings?, \d+ notes?", line)]


def nightly_type_summary(result: GateRun) -> str:
    types = [job for job in result.jobs if job.kind is GateJobKind.TYPE_CHECK]
    if not types:
        return "did not run"
    failed_types = [job for job in types if job.returncode]
    if not failed_types:
        return "passed"
    summaries = type_check_summaries("\n".join(job.output for job in failed_types))
    return f"failed with {summaries[-1]}" if summaries else "failed"


_NIGHTLY_TESTS_NOT_DUE = "not part of this check"


@dataclass(frozen=True)
class NightlyNoticeUnreceived:
    """No receipt exists for this result."""


@dataclass(frozen=True)
class NightlyNoticeReceived:
    at: str


@dataclass(frozen=True)
class NightlyFixUnassigned:
    """No unit owns the fix yet."""


@dataclass(frozen=True)
class NightlyFixAssigned:
    unit: str
    at: str


@dataclass(frozen=True)
class NightlyAlertUnsent:
    """The production owner has no alert about the missing assignment."""


@dataclass(frozen=True)
class NightlyAlertSent:
    at: str


@dataclass(frozen=True)
class NightlyNoticePending:
    """Keep the exact assignment notice until the unit accepts it."""
    text: str


@dataclass(frozen=True)
class LegacyNightlyPushIneligible:
    """The saved result has no service identity and cannot send a push."""


@dataclass(frozen=True)
class NightlyPushSuppressed:
    suppressed: Literal[True] = True


@dataclass(frozen=True)
class NightlyPushWaitingForAssignment:
    after: str


@dataclass(frozen=True)
class NightlyPushAccepted:
    at: str


class NightlyResultOrigin(StrEnum):
    UNRECORDED = "unrecorded"
    NIGHTLY = "nightly"


@dataclass(frozen=True)
class NightlyRedResult:
    id: str
    branch: str
    tree: str
    finished: str
    failures: tuple[str, ...]
    types: str
    tests: str
    received: NightlyNoticeUnreceived | NightlyNoticePending | NightlyNoticeReceived = NightlyNoticeUnreceived()
    assignment: NightlyFixUnassigned | NightlyFixAssigned = NightlyFixUnassigned()
    delivery: LegacyNightlyPushIneligible | NightlyPushSuppressed | NightlyPushWaitingForAssignment | NightlyPushAccepted = (
        NightlyPushSuppressed())
    origin: NightlyResultOrigin = NightlyResultOrigin.UNRECORDED


@contextmanager
def red_result_lock(name: str, kind: str, *, wait: bool) -> Generator[Path]:
    directory = gate_state_dir() / name
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise GateRefused(f"another {kind} operation is running; retry") from error
        yield directory


def nightly_red_lock(*, wait: bool = False) -> AbstractContextManager[Path]:
    return red_result_lock("nightly-red", "nightly result", wait=wait)


def main_red_lock(*, wait: bool = False) -> AbstractContextManager[Path]:
    return red_result_lock("main-red", "main red result", wait=wait)


def save_nightly_red(directory: Path, result: NightlyRedResult) -> None:
    saved = asdict(result)
    if result.origin is NightlyResultOrigin.UNRECORDED:
        del saved["origin"]
    write_text_atomic(directory / f"{result.id}.json", json.dumps(saved) + "\n")


@dataclass(frozen=True)
class SavedRedRecord:
    """Read the tables of one saved red result and name its file in each refusal."""

    path: Path
    kind: str

    def table(self, value: object) -> dict[str, object]:
        if not isinstance(value, dict):
            raise GateRefused(f"{self.path}: expected a {self.kind} table")
        return cast(dict[str, object], value)

    def text(self, values: dict[str, object], key: str) -> str:
        value = values.get(key)
        if not isinstance(value, str) or not value:
            raise GateRefused(f"{self.path}: missing {self.kind} {key}")
        return value

    def at(self, values: dict[str, object], key: str) -> str:
        value = self.text(values, key)
        if datetime.fromisoformat(value).tzinfo is None:
            raise GateRefused(f"{self.path}: {self.kind} time has no time zone")
        return value

    def lines(self, values: dict[str, object], key: str) -> tuple[str, ...]:
        value = values.get(key)
        if not isinstance(value, list) or not all(isinstance(line, str) for line in cast(list[object], value)):
            raise GateRefused(f"{self.path}: expected {self.kind} {key} lines")
        return tuple(cast(list[str], value))

    def identity(self, values: dict[str, object]) -> str:
        identity = self.text(values, "id")
        if identity != self.path.stem or not re.fullmatch(r"[a-zA-Z0-9_-]+", identity):
            raise GateRefused(f"{self.path}: {self.kind} identity differs")
        return identity

    def assignment(self, values: dict[str, object]) -> NightlyFixUnassigned | NightlyFixAssigned:
        assignment = self.table(values.get("assignment"))
        return NightlyFixAssigned(self.text(assignment, "unit"), self.at(assignment, "at")) if assignment else NightlyFixUnassigned()

    def alert(self, value: object) -> NightlyAlertUnsent | NightlyAlertSent:
        alerted = self.table(value)
        return NightlyAlertSent(self.at(alerted, "at")) if alerted else NightlyAlertUnsent()


def read_nightly_red(path: Path) -> NightlyRedResult:
    record = SavedRedRecord(path, "nightly result")
    saved = record.table(cast(object, json.loads(path.read_text())))
    failures = record.lines(saved, "failures")
    identity = record.identity(saved)
    # Only a saved notice needs a retry. Older receipts refer to the production owner.
    received, delivery = (record.table(saved.get(key, {})) for key in ("received", "delivery"))
    push: LegacyNightlyPushIneligible | NightlyPushSuppressed | NightlyPushWaitingForAssignment | NightlyPushAccepted
    if "after" in delivery:
        push = NightlyPushWaitingForAssignment(record.at(delivery, "after"))
    elif delivery.get("suppressed") is True:
        push = NightlyPushSuppressed()
    elif delivery:
        push = NightlyPushAccepted(record.at(delivery, "at"))
    else:
        push = LegacyNightlyPushIneligible()
    receipt = (NightlyNoticePending(record.text(received, "text")) if "text" in received else
               NightlyNoticeReceived(record.at(received, "at")) if received else NightlyNoticeUnreceived())
    if "origin" not in saved:
        origin = (NightlyResultOrigin.NIGHTLY if delivery and saved.get("tests") == _NIGHTLY_TESTS_NOT_DUE
                  else NightlyResultOrigin.UNRECORDED)
    elif saved["origin"] == NightlyResultOrigin.NIGHTLY.value:
        origin = NightlyResultOrigin.NIGHTLY
    else:
        raise GateRefused(f"{path}: invalid nightly result origin")
    return NightlyRedResult(identity, record.text(saved, "branch"), record.text(saved, "tree"),
        record.at(saved, "finished"), failures, record.text(saved, "types"), record.text(saved, "tests"),
        receipt, record.assignment(saved), push, origin=origin)


def _read_main_nightly_red(path: Path) -> NightlyRedResult | None:
    """Skip results from other branches and legacy hand checks."""
    result = read_nightly_red(path)
    if result.branch != TYPE_CHECK_BRANCH:
        return None
    if result.origin is NightlyResultOrigin.UNRECORDED and result.tests == _NIGHTLY_TESTS_NOT_DUE:
        return None
    return result


def push_nightly_result(result: NightlyRedResult, minutes: int) -> bool:
    from scripts.production import nightly_run

    return nightly_run.send_push(result.branch, "nightly.unassigned",
        lambda: nightly_run.unassigned_values(result.types, result.tests, minutes), result_id=result.id)


def send_nightly_red(directory: Path, result: NightlyRedResult) -> bool:
    if (not isinstance(result.delivery, NightlyPushWaitingForAssignment)
            or not isinstance(result.assignment, NightlyFixUnassigned)):
        return False
    after = datetime.fromisoformat(result.delivery.after)
    if datetime.now(UTC) < after:
        return False
    minutes = (after - datetime.fromisoformat(result.finished)) // timedelta(minutes=1)
    if not push_nightly_result(result, minutes):
        return False
    save_nightly_red(directory, replace(result, delivery=NightlyPushAccepted(datetime.now(UTC).isoformat())))
    return True


def _caller_production(record: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Find the showrunner above the calling session, or None when the caller has no staff row."""
    from scripts.production import staff
    from scripts.production.development_roles import base_kind

    member = record.by_current_session(staff.caller_identity())
    while member is not None and base_kind(member.kind) != "showrunner":
        member = record.parent_of(member)
    return member


def assign_nightly_red(unit: str, identity: str = "") -> int:
    from scripts.production import staff
    record = staff.snapshot()
    production = None if "/" in unit else _caller_production(record)
    row = record.by_member_reference(unit) or record.by_path(unit if production is None else f"{production.name}/{unit}")
    if row is None or row.kind != "unit" or record.parent_of(row) is None:
        raise GateRefused(f"{unit}: choose a unit director by staff ID or <production>/<unit> path")
    if re.fullmatch(r"[a-zA-Z0-9_-]+", identity) and (gate_state_dir() / "main-red" / f"{identity}.json").is_file():
        return assign_main_red(row, identity)
    with nightly_red_lock() as directory:
        results = [result for path in sorted(directory.glob("*.json"))
                   if (result := _read_main_nightly_red(path)) is not None]
        if identity:
            results = [result for result in results if result.id == identity]
        else:
            unassigned = [result for result in results if isinstance(result.assignment, NightlyFixUnassigned)]
            results = unassigned or sorted(results, key=lambda result: result.finished)[-1:]
        if len(results) != 1:
            raise GateRefused("choose one saved red result with --result ID")
        result = results[0]
        assignment = result.assignment
        if isinstance(assignment, NightlyFixAssigned):
            if assignment.unit == row.id:
                print("unchanged")
                return 0
            if not identity:
                raise GateRefused(f"{result.id}: another unit already owns this fix")
        _ = _assign_nightly_fix(directory, result, row)
        if isinstance(assignment, NightlyFixAssigned):
            print(f"{result.id}: moved from {assignment.unit} to {row.id}")
        else:
            print("done")
    return 0


def _nightly_fix_unit(members: staff.StaffSnapshot) -> staff.StaffRow:
    from scripts.copies import copies
    from scripts.production import staff

    try:
        unit = copies.fallback_owner("verify")
    except copies.CopyError as error:
        raise GateRefused(str(error)) from error
    row = members.by_id(staff.StaffId(unit))
    if row is None or row.kind != "unit":
        raise GateRefused(f"{unit} is not a unit in staff")
    return row


def check_nightly_reds() -> tuple[bool, bool]:
    from scripts.production import staff

    if not (gate_state_dir() / "nightly-red").is_dir():
        return False, False
    changed = failed = False
    errors = (GateRefused, ImportError, OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError)
    with nightly_red_lock() as directory, cancellation.deferred_stops():
        for path in sorted(directory.glob("*.json")):
            cancellation.check()
            try:
                result = _read_main_nightly_red(path)
                if result is None or result.origin is not NightlyResultOrigin.NIGHTLY:
                    continue
                if isinstance(result.assignment, NightlyFixUnassigned):
                    try:
                        delivered = _assign_nightly_fix(directory, result, _nightly_fix_unit(staff.snapshot()))
                    except errors:
                        # The assignment can survive a failure to save the notice receipt.
                        changed = send_nightly_red(directory, read_nightly_red(path)) or changed
                        raise
                elif isinstance(result.received, NightlyNoticePending):
                    members = staff.snapshot()
                    unit = members.by_id(staff.StaffId(result.assignment.unit))
                    if unit is None or unit.kind != "unit":
                        delivered = _assign_nightly_fix(directory, result, _nightly_fix_unit(members))
                    else:
                        delivered = _deliver_nightly_fix(directory, result, unit, result.received.text)
                else:
                    continue
                changed = True
                failed = failed or not delivered
            except errors as error:
                print(f"Nightly result check for {path.stem}: {error}", file=sys.stderr)
                failed = True
    return changed, failed


def check_nightly_assignments() -> int:
    from scripts.production import showrunners
    notices = showrunners.NoticeBatch()
    with main_red_lock() if (gate_state_dir() / "main-red").is_dir() else nullcontext() as directory:
        changed, failed = check_nightly_reds()
        main_alerted, main_failed = alert_main_red_unassigned(directory, notices) if directory is not None else (False, False)
    print("done" if changed or main_alerted else "unchanged")
    return int(failed or main_failed)


MAIN_REF = "refs/remotes/origin/main"


@dataclass(frozen=True)
class MainRedOpen:
    """No later main run of the module passed."""


@dataclass(frozen=True)
class MainRedClosed:
    at: str
    tree: str


@dataclass(frozen=True)
class MainRedResult:
    """A test module that stays red on an origin/main first-parent commit."""

    id: str
    module: str
    commit: str
    tree: str
    latest: str
    finished: str
    team: str
    lines: tuple[str, ...]
    assignment: NightlyFixUnassigned | NightlyFixAssigned = NightlyFixUnassigned()
    alerted: NightlyAlertUnsent | NightlyAlertSent = NightlyAlertUnsent()
    closed: MainRedOpen | MainRedClosed = MainRedOpen()


def save_main_red(directory: Path, result: MainRedResult) -> None:
    write_text_atomic(directory / f"{result.id}.json", json.dumps(asdict(result)) + "\n")


def read_main_red(path: Path) -> MainRedResult:
    record = SavedRedRecord(path, "main red result")
    saved = record.table(cast(object, json.loads(path.read_text())))
    closed = record.table(saved.get("closed"))
    return MainRedResult(record.identity(saved), record.text(saved, "module"), record.text(saved, "commit"),
        record.text(saved, "tree"), record.text(saved, "latest"), record.at(saved, "finished"),
        record.text(saved, "team"), record.lines(saved, "lines"), record.assignment(saved),
        record.alert(saved.get("alerted")),
        MainRedClosed(record.at(closed, "at"), record.text(closed, "tree")) if closed else MainRedOpen())


@dataclass(frozen=True)
class MainRunRed:
    """A red module of a finished run, with the team that gets its notice."""

    module: str
    team: str
    change: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class MainRun:
    """The module results of one finished gate run on one commit."""

    commit: str
    parent: str
    tree: str
    passed: tuple[str, ...]
    red: tuple[MainRunRed, ...]


def main_run_path(directory: Path, commit: str) -> Path:
    return directory / "pending" / f"{commit}.json"


def read_main_run(path: Path) -> MainRun:
    record = SavedRedRecord(path, "main candidate run")
    saved = record.table(cast(object, json.loads(path.read_text())))
    red = saved.get("red")
    if not isinstance(red, list):
        raise GateRefused(f"{path}: expected main candidate run red modules")
    tables = [record.table(item) for item in cast(list[object], red)]
    run = MainRun(record.text(saved, "commit"), record.text(saved, "parent"), record.text(saved, "tree"),
                  record.lines(saved, "passed"),
                  tuple(MainRunRed(record.text(table, "module"), record.text(table, "team"), record.text(table, "change"),
                                   record.lines(table, "lines")) for table in tables))
    if path.stem != run.commit:
        raise GateRefused(f"{path}: main candidate run commit differs")
    return run


def _main_red_lines(output: str, limit: int) -> tuple[str, ...]:
    lines = output.splitlines()
    start = next((index for index, line in enumerate(lines) if re.match(r"(?:FAIL|ERROR): ", line)), 0)
    return tuple(_nightly_diagnostic_line(line, limit) for line in lines[start:start + NIGHTLY_TYPE_DIAGNOSTIC_LINES])


def _main_red_team(repo: Path, commit: str, job: GateJobResult, receipts: Sequence[NightlyMergeReceipt],
                   members: staff.StaffSnapshot, owner: staff.StaffRow | None, owner_id: str) -> tuple[str, str]:
    """Name the team of a red module and the change it comes from: the failing test line, else the last module change."""
    from scripts.production import staff
    path = f"scripts/{job.suite}/{job.module}"
    blamed = ""
    author: staff.StaffRow | NoNightlyAuthor = NoNightlyAuthor()
    try:
        failing = re.search(rf'File "[^"]*/{re.escape(path)}", line ([1-9]\d*), in test', job.output)
        if failing:
            blame = git(repo, "blame", "--porcelain", "-L", f"{failing[1]},{failing[1]}", commit, "--", path)
            blamed = blame.stdout.split(" ", 1)[0] if blame.returncode == 0 else ""
        blamed = blamed or checked_git(repo, "log", "-1", "--format=%H", commit, "--", path)
        if blamed:
            author = _nightly_author(repo, commit, blamed, receipts, members, staff.StaffId(owner_id))
    except (GateRefused, OSError, ValueError, KeyError, subprocess.SubprocessError):
        author = NoNightlyAuthor()
    team = members.parent_of(author) if isinstance(author, staff.StaffRow) else None
    if isinstance(author, staff.StaffRow) and team is not None:
        return team.name, f"The failing test comes from change {blamed[:10]} of {author.name}."
    change = f"No author unit was found for change {blamed[:10]}." if blamed else "No change was found for the module."
    return (owner.name if owner is not None else owner_id), change


def _main_run(repo: Path, run: GateRun, commit: str, parent: str) -> MainRun:
    from scripts.production import staff
    jobs = [job for job in run.jobs if job.kind is GateJobKind.TEST_MODULE]
    red: list[MainRunRed] = []
    if any(job.returncode for job in jobs):
        members = staff.snapshot()
        owner_id = nightly_owner(GateArguments(merge_branch="main"))
        owner = members.by_id(staff.StaffId(owner_id))
        receipts = _nightly_merge_receipts()
        limit = conf.read("gate").whole("nightly.type_line_bytes")
        for job in jobs:
            if job.returncode:
                team, change = _main_red_team(repo, commit, job, receipts, members, owner, owner_id)
                red.append(MainRunRed(f"{job.suite}/{job.module}", team, change, _main_red_lines(job.output, limit)))
    return MainRun(commit, parent, checked_git(repo, "rev-parse", f"{commit}^{{tree}}"),
                   tuple(f"{job.suite}/{job.module}" for job in jobs if not job.returncode), tuple(red))


def _count_main_run(directory: Path, repo: Path, run: MainRun, *, owner_told: bool = False) -> None:
    """Join or close the open result of each module, then tell the team of each new red module."""
    from scripts.production import showrunners
    from scripts.production import staff
    now = datetime.now(UTC).isoformat()
    red = {item.module: item for item in run.red}
    open_modules: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        result = read_main_red(path)
        if not isinstance(result.closed, MainRedOpen) or (result.module not in red and result.module not in run.passed):
            continue
        open_modules.add(result.module)
        if run.commit == result.latest or git(repo, "merge-base", "--is-ancestor", result.latest, run.commit).returncode:
            continue
        if result.module in red:
            save_main_red(directory, replace(result, latest=run.commit))
            print(f"Main red {result.module} at {run.commit[:10]} joins result {result.id}.", flush=True)
        else:
            save_main_red(directory, replace(result, closed=MainRedClosed(now, run.tree)))
            open_modules.discard(result.module)
            print(f"Main red result {result.id} closed: {result.module} passed at {run.commit[:10]}.", flush=True)
    new = [item for item in run.red if item.module not in open_modules]
    owner = staff.snapshot().by_id(staff.StaffId(nightly_owner(GateArguments(merge_branch="main")))) if new and owner_told else None
    for item in new:
        if owner is not None and item.team == owner.name:
            print(f"Main red {item.module}: the nightly notice to {item.team} covers it.", flush=True)
            continue
        identity = hashlib.sha256(f"{item.module}\n{run.tree}\n{now}".encode()).hexdigest()[:24]
        save_main_red(directory, MainRedResult(identity, item.module, run.commit, run.tree, run.commit, now, item.team, item.lines))
        outcome = showrunners.tell(item.team, f"main-red:{run.tree[:12]}:{item.module}",
            f"Test module {item.module} is red on main at commit {run.commit[:10]}. {item.change}\n" + "\n".join(item.lines)
            + f"\nAssign the fix, then run gate.py nightly-assigned --result {identity} --unit UNIT.", sender="gate")
        print(f"Main red notice: {outcome}", flush=True)


def _keep_main_candidate(directory: Path, run: MainRun, main_tip: str) -> None:
    """Keep a candidate run until its push; drop kept runs of candidates that main passed by."""
    pending = directory / "pending"
    pending.mkdir(exist_ok=True)
    for path in sorted(pending.glob("*.json")):
        if path.stem != run.commit and read_main_run(path).parent != main_tip:
            path.unlink()
    path = main_run_path(directory, run.commit)
    if path.is_file():
        # A later run of the same commit, such as a red module run again alone, replaces the result of each module it ran.
        kept = read_main_run(path)
        ran = set(run.passed) | {item.module for item in run.red}
        run = replace(run, passed=tuple(sorted((set(kept.passed) - ran) | set(run.passed))),
                      red=(*(item for item in kept.red if item.module not in ran), *run.red))
    write_text_atomic(path, json.dumps(asdict(run)) + "\n")
    print(f"Main candidate {run.commit[:10]}: its module results count after its push to main.", flush=True)


def record_main_red(repo: Path, run: GateRun, *, owner_told: bool = False) -> None:
    """Tell the team of each test module that stays red on main.

    A run counts on an origin/main first-parent commit. A run on a main candidate, a commit whose
    first parent is on main such as a merge gate's merge commit, is kept; record_pushed_main counts
    it after the push. A team run on its own change does not count. A run stopped at its time limit
    or by SIGTERM did not finish. A run of a checkout with uncommitted changes does not count: its
    results are not those of the commit. A red on a newer main commit joins the open result of its module,
    and a pass on a later main commit closes it. With owner_told, the production owner already has
    the notice, so a red without a team gets no second one.
    """
    if run.time_limit_report or _GATE_RECEIVED_SIGTERM.get():
        return
    try:
        listing = git(repo, "rev-list", "--first-parent", MAIN_REF)
        if listing.returncode:
            return
        main = listing.stdout.split()
        commit = checked_git(repo, "rev-parse", "HEAD")
        parent = git(repo, "rev-parse", "--verify", "-q", "HEAD^1").stdout.strip()
        if commit not in main and parent not in main:
            return
        if checked_git(repo, "status", "--porcelain", "--untracked-files=normal"):
            print(f"Main red: the checkout at {commit[:10]} has uncommitted changes; its run does not count.", flush=True)
            return
        result = _main_run(repo, run, commit, parent)
        with main_red_lock(wait=True) as directory:
            if commit in main:
                _count_main_run(directory, repo, result, owner_told=owner_told)
            else:
                _keep_main_candidate(directory, result, main[0])
    except (GateRefused, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Main red notice could not be sent: {error}", flush=True)


def record_pushed_main(repo: Path, tip: str) -> None:
    """Count the kept run of a main candidate once a push put it on origin main.

    The push can come from another checkout, so origin is asked for its main.
    """
    if not main_run_path(gate_state_dir() / "main-red", tip).is_file():
        return
    try:
        main = checked_git(repo, "ls-remote", "origin", "refs/heads/main").split("\t", 1)[0]
        if main != tip and tip not in git(repo, "rev-list", "--first-parent", main).stdout.split():
            print(f"Main candidate {tip[:10]} is not on origin main; its run does not count.", flush=True)
            return
        with main_red_lock(wait=True) as directory:
            path = main_run_path(directory, tip)
            if path.is_file():
                _count_main_run(directory, repo, read_main_run(path))
                path.unlink()
    except (GateRefused, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Main red notice could not be sent: {error}", flush=True)


def assign_main_red(row: staff.StaffRow, identity: str) -> int:
    with main_red_lock() as directory:
        result = read_main_red(directory / f"{identity}.json")
        if isinstance(result.assignment, NightlyFixAssigned):
            if result.assignment.unit != str(row.id):
                raise GateRefused(f"{result.id}: another unit already owns this fix")
            print("unchanged")
            return 0
        save_main_red(directory, replace(result, assignment=NightlyFixAssigned(str(row.id), datetime.now(UTC).isoformat())))
        print("done")
    return 0


def alert_main_red_unassigned(directory: Path, notices: showrunners.NoticeBatch) -> tuple[bool, bool]:
    """Tell the team once in each assignment window that an open main red result has no assigned fix."""
    changed = failed = False
    window = timedelta(minutes=conf.read("gate").whole("nightly_assign_minutes"))
    for path in sorted(directory.glob("*.json")):
        try:
            result = read_main_red(path)
            now = datetime.now(UTC)
            since = datetime.fromisoformat(result.alerted.at if isinstance(result.alerted, NightlyAlertSent)
                                           else result.finished)
            if (not isinstance(result.assignment, NightlyFixUnassigned) or not isinstance(result.closed, MainRedOpen)
                    or now - since < window):
                continue
            minutes = int((now - datetime.fromisoformat(result.finished)).total_seconds() // 60)
            outcome = notices.tell(result.team, f"main-red-unassigned:{result.id}",
                f"Test module {result.module} is red on main since commit {result.commit[:10]}"
                + f" and has no assigned fix after {minutes} minutes."
                + f" Assign the fix: gate.py nightly-assigned --result {result.id} --unit UNIT.", sender="gate")
            if outcome is not None:
                print(f"Main red assignment alert: {outcome}", flush=True)
            if outcome == f"told {result.team}":
                save_main_red(directory, replace(result, alerted=NightlyAlertSent(now.isoformat())))
                changed = True
        except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Main red result check: {error}", file=sys.stderr)
            failed = True
    return changed, failed


@dataclass(frozen=True)
class NightlyMergeReceipt:
    checkpoint: str
    merge: str
    at: float
    issue: str


@dataclass(frozen=True)
class NoNightlyAuthor:
    """The blamed commit has no identified author unit."""


def _nightly_merge_receipts() -> list[NightlyMergeReceipt]:
    from scripts.lib import unit_runs
    path = unit_runs.history_root() / "merge_receipts.jsonl"
    receipts: list[NightlyMergeReceipt] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            with cancellation.deferred_stops():
                for line in handle:
                    cancellation.check()
                    try:
                        raw = cast(object, json.loads(line))
                    except ValueError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    record = cast(dict[str, object], raw)
                    if record.get("event_type") != "merge_receipt":
                        continue
                    source, merge, at = (record.get(key) for key in ("source_checkpoint", "merge_commit", "timestamp_epoch"))
                    issue = record.get("issue")
                    if isinstance(source, str) and isinstance(merge, str) and isinstance(at, (int, float)):
                        receipts.append(NightlyMergeReceipt(source, merge, at, issue if isinstance(issue, str) else ""))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"Nightly merge receipts could not be read: {error}", flush=True)
    return sorted(receipts, key=lambda receipt: receipt.at)


def _nightly_plan_author(issue: str, production: staff.StaffId,
                         members: staff.StaffSnapshot) -> staff.StaffRow | NoNightlyAuthor:
    from scripts.production import staff
    from scripts.agents import remote
    from scripts.production import session_staff, unit_config
    if not issue:
        return NoNightlyAuthor()
    plan = Path(issue)
    resolver = session_staff.RowResolver(members)
    machine = remote.local_machine()
    matches: list[staff.StaffRow] = []
    for row in members.find(kind="unit", parent=production):
        if not isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)) or row.worktree.machine != machine:
            continue
        try:
            config = resolver.unit_config(row)
        except (OSError, ValueError):
            continue
        if isinstance(config, unit_config.UnitConfig) and isinstance(config.plan, unit_config.PlanFile) and config.plan.path == plan:
            matches.append(row)
    return matches[0] if len(matches) == 1 else NoNightlyAuthor()


def _nightly_author(repo: Path, tip: str, blamed: str, receipts: Sequence[NightlyMergeReceipt],
                    members: staff.StaffSnapshot, production: staff.StaffId) -> staff.StaffRow | NoNightlyAuthor:
    from scripts.production import change_review, unit_names
    subject = checked_git(repo, "show", "-s", "--format=%s", blamed)
    match = re.fullmatch(rf"fast-track\(({unit_names.NAME.pattern})\):\s+.+", subject)
    if match:
        rows = [row for row in members.find(kind="unit") if row.name == match[1]]
        return rows[0] if len(rows) == 1 else NoNightlyAuthor()
    if not receipts:
        return NoNightlyAuthor()

    descendants = set(checked_git(repo, "rev-list", "--ancestry-path", f"{blamed}..{tip}").splitlines())
    descendants.add(blamed)
    for receipt in receipts:
        if receipt.checkpoint not in descendants or receipt.merge not in descendants:
            continue
        parents, _, merge_subject = checked_git(repo, "show", "-s", "--format=%P%n%s", receipt.merge).partition("\n")
        if len(parents.split()) < 2 or merge_subject.startswith("Merge origin/main into "):
            continue
        ancestry = git(repo, "merge-base", "--is-ancestor", blamed, f"{receipt.merge}^1")
        if ancestry.returncode == 0:
            continue
        if ancestry.returncode != 1:
            raise GateRefused(f"Could not check the first parent of {receipt.merge}. {failure_detail(ancestry)}")
        producer = change_review.merge_producer(receipt.merge)
        if isinstance(producer, str):
            row = members.by_id(producer)
            return row if row is not None and row.kind == "unit" else NoNightlyAuthor()
        return _nightly_plan_author(receipt.issue, production, members)
    return NoNightlyAuthor()


@dataclass(frozen=True)
class NightlyUnitDiagnostic:
    text: str
    path: Path
    number: str


AWS_GATE_REPO_ROOT = Path("/var/lib/gate-trial/repo")


def _nightly_diagnostic_line(line: str, limit: int) -> str:
    encoded = line.encode()
    if len(encoded) <= limit:
        return line
    return encoded[:limit - 3].decode(errors="ignore") + "..."


def _nightly_type_recheck(diagnostics: Sequence[NightlyUnitDiagnostic], limit: int) -> str:
    files = sorted({item.path.as_posix() for item in diagnostics})
    arguments = shlex.join("./" + path if path.startswith("-") else path for path in files)
    listed = _nightly_diagnostic_line(arguments, limit)
    if listed != arguments:
        return f"Files include {listed}\nRun `basedpyright` on these files to see every diagnostic."
    return f"Run `basedpyright {listed}` to see every diagnostic in these files."


def _nightly_diagnostic_excerpt(lines: Sequence[str], limit: int) -> str:
    shown = "\n".join(_nightly_diagnostic_line(line, limit) for line in lines[:NIGHTLY_TYPE_DIAGNOSTIC_LINES])
    omitted = len(lines) - NIGHTLY_TYPE_DIAGNOSTIC_LINES
    return f"{shown}\n{omitted} other diagnostic lines omitted." if omitted > 0 else shown


def _nightly_diagnostics(lines: Sequence[str], repo: Path = AWS_GATE_REPO_ROOT) -> list[NightlyUnitDiagnostic]:
    pattern = re.compile(r"\s*(.+):([1-9]\d*):\d+ - (?:error|warning|information|note):.*")
    items: list[NightlyUnitDiagnostic] = []
    with cancellation.deferred_stops():
        for line in lines:
            cancellation.check()
            if match := pattern.fullmatch(line):
                path = Path(match[1])
                if path.is_relative_to(repo):
                    path = path.relative_to(repo)
                elif path.is_relative_to(AWS_GATE_REPO_ROOT):
                    path = path.relative_to(AWS_GATE_REPO_ROOT)
                items.append(NightlyUnitDiagnostic(line.strip(), path, match[2]))
    return items


def _nightly_diagnostic_text(items: Sequence[NightlyUnitDiagnostic], failures: Sequence[str] = ()) -> str:
    try:
        limit = conf.read("gate").whole("nightly.type_line_bytes")
    except conf.Unusable as error:
        return str(error)
    if not items:
        return _nightly_diagnostic_excerpt(failures, limit)
    return _nightly_diagnostic_excerpt([item.text for item in items], limit) + "\n" + _nightly_type_recheck(items, limit)


def _send_nightly_notice(unit: staff.StaffRow, identity: str, text: str, *, key: str = "") -> bool:
    from scripts.production import showrunners
    try:
        notice = showrunners.send_to_address(f"session:{unit.current_session}",
            key or f"gate-nightly:{identity}:{unit.id}", text, recipient=unit.name, sender="gate")
        if not notice.failed:
            return True
        reason = " ".join(notice.lines)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = str(error)
    print(f"Could not tell {unit.name} about nightly result {identity}. {reason}", file=sys.stderr)
    return False


def _deliver_nightly_fix(directory: Path, result: NightlyRedResult, unit: staff.StaffRow, text: str) -> bool:
    assert isinstance(result.assignment, NightlyFixAssigned)
    key = f"gate-nightly:{result.id}:{unit.id}:{result.assignment.at}"
    if not _send_nightly_notice(unit, result.id, text, key=key):
        return False
    save_nightly_red(directory, replace(result, received=NightlyNoticeReceived(datetime.now(UTC).isoformat())))
    return True


def _assign_nightly_fix(directory: Path, result: NightlyRedResult, unit: staff.StaffRow,
                        items: Sequence[NightlyUnitDiagnostic] | None = None) -> bool:
    if items is None:
        items = _nightly_diagnostics(result.failures)
    text = (f"The gate assigned the fix for nightly result {result.id} to {unit.name}. Fix it in your next phase.\n"
            + _nightly_diagnostic_text(items, result.failures))
    result = replace(result, assignment=NightlyFixAssigned(unit.id, datetime.now(UTC).isoformat()),
                     delivery=NightlyPushSuppressed() if isinstance(result.delivery, NightlyPushWaitingForAssignment)
                     else result.delivery, received=NightlyNoticePending(text))
    save_nightly_red(directory, result)
    return _deliver_nightly_fix(directory, result, unit, text)


def _nightly_authors(repo: Path, tip: str, production: staff.StaffId, members: staff.StaffSnapshot,
                     items: list[NightlyUnitDiagnostic]
                     ) -> tuple[dict[staff.StaffId, tuple[staff.StaffRow, list[NightlyUnitDiagnostic]]],
                                list[NightlyUnitDiagnostic]]:
    from scripts.production import staff
    receipts = _nightly_merge_receipts() if items else []
    authors: dict[str, staff.StaffRow | NoNightlyAuthor] = {}
    by_unit: dict[staff.StaffId, tuple[staff.StaffRow, list[NightlyUnitDiagnostic]]] = {}
    unknown: list[NightlyUnitDiagnostic] = []
    with cancellation.deferred_stops():
        for item in items:
            cancellation.check()
            try:
                blame = checked_git(repo, "blame", "--porcelain", "-L", f"{item.number},{item.number}", tip, "--", str(item.path))
                blamed = blame.split(" ", 1)[0]
                if blamed not in authors:
                    authors[blamed] = _nightly_author(repo, tip, blamed, receipts, members, production)
                author = authors[blamed]
            except (GateRefused, OSError, ValueError, KeyError, staff.StaffRefused, subprocess.SubprocessError):
                author = NoNightlyAuthor()
            if isinstance(author, NoNightlyAuthor):
                unknown.append(item)
            else:
                by_unit.setdefault(author.id, (author, []))[1].append(item)
    return by_unit, unknown


def tell_nightly_red(args: GateArguments, tree: str, failed: Sequence[str], *,
                     type_failures: Sequence[GateJobResult] = (), result_id: str = "", assigned: str = "",
                     author_notices: Sequence[str] = (), types_only: bool = False,
                     ) -> NightlyNoticeReceived | NightlyNoticeUnreceived:
    from scripts.production import showrunners
    from scripts.production import change_review, staff
    requires_full = not types_only and (bool(failed) or not type_failures)
    try:
        names = read_step_names()
        if requires_full:
            integrate = names.shown("integrate")
            test_all = names.shown("test-all")
            detail = (f"Failed modules: {', '.join(failed) or '(runner failure)'}. "
                      + f"The {integrate} and {test_all} jobs run the full suite again"
                      + " while the full-required marker exists.")
        elif types_only and not type_failures:
            detail = f"The type check did not finish: {', '.join(failed) or '(runner failure)'}."
        elif types_only:
            detail = "This run checks types only. A type failure does not require full test runs."
        else:
            detail = "Tests passed. A type failure does not require full test runs."
        if type_failures or author_notices:
            try:
                limit = conf.read("gate").whole("nightly.type_line_bytes")
            except conf.Unusable as error:
                detail += f"\nType check failed:\n{error}"
            else:
                if type_failures:
                    lines = [line for job in type_failures for line in job.output.splitlines()]
                    summaries = type_check_summaries("\n".join(lines))
                    diagnostics = [line for line in lines if line not in summaries]
                    detail += "\nType check failed:\n" + "\n".join(
                        _nightly_diagnostic_line(line, limit) for line in diagnostics[:NIGHTLY_TYPE_DIAGNOSTIC_LINES])
                    detail += f"\n{max(0, len(diagnostics) - NIGHTLY_TYPE_DIAGNOSTIC_LINES)} other diagnostic lines omitted."
                    if summaries:
                        detail += "\n" + summaries[-1]
                if author_notices:
                    detail += "\n" + _nightly_diagnostic_excerpt(author_notices, limit)
        if result_id:
            summary = (f"The gate assigned the fix for result {result_id} to {assigned}." if assigned else
                       f"The gate will retry assignment for result {result_id}.")
            detail = summary + "\n" + detail
        owner = nightly_owner_name(args)
        job = names.shown("test-nightly")
        outcome = showrunners.tell(owner, f"gate-nightly:{tree}",
                                   f"The {job} job failed on {args.merge_branch} at tree {tree}. " + detail)
        print(f"Nightly notice: {outcome}", flush=True)
        if outcome == f"told {owner}":
            return NightlyNoticeReceived(datetime.now(UTC).isoformat())
    except (GateRefused, change_review.ChangeReviewError, OSError, ValueError, staff.StaffRefused) as error:
        marker_note = "; full-required marker kept" if requires_full else ""
        print(f"Nightly notice could not be sent: {error}{marker_note}", flush=True)
    return NightlyNoticeUnreceived()


def nightly_failures(run: GateRun) -> tuple[list[GateJobResult], list[str]]:
    """Split a red run into its failed type checks and the names of its other failed jobs."""
    type_failures = [job for job in run.jobs if job.returncode and job.kind is GateJobKind.TYPE_CHECK]
    failed = [f"{job.suite}/{job.module}" for job in run.jobs
              if job.returncode and job.kind is not GateJobKind.TYPE_CHECK]
    return type_failures, failed


def report_nightly_red(args: GateArguments, repo: Path, commit: str, tree: str, run: GateRun, owner: str, *,
                       types_only: bool = False) -> None:
    """Report the failure to staff. Save a result for the daily service's type check."""
    from scripts.production import staff
    from scripts.build_queue import named_machines

    type_failures, failed = nightly_failures(run)
    now = datetime.now(UTC)
    identity = hashlib.sha256(f"{args.merge_branch}\n{tree}\n{now.isoformat()}".encode()).hexdigest()[:24]
    failed_jobs = [*failed, run.time_limit_report] if run.time_limit_report else failed
    daily = (types_only and args.merge_branch == TYPE_CHECK_BRANCH
             and named_machines.in_service(os.getpid(), proc=Path("/proc")))
    failures = tuple(line for job in run.jobs if job.returncode
                     for line in (f"{job.suite}/{job.module}", *job.output.splitlines()))
    if run.time_limit_report:
        failures += (run.time_limit_report,)
    result = NightlyRedResult(identity, args.merge_branch, tree, now.isoformat(), failures,
                              nightly_type_summary(run), _NIGHTLY_TESTS_NOT_DUE, origin=NightlyResultOrigin.NIGHTLY)
    details: list[str] = []
    assigned = ""
    with ExitStack() as locks:
        directory = None
        if daily:
            with cancellation.deferred_stops():
                window = timedelta(minutes=conf.read("gate").whole("nightly_assign_minutes"))
                result = replace(result, delivery=NightlyPushWaitingForAssignment((now + window).isoformat()))
                directory = locks.enter_context(nightly_red_lock(wait=True))
                save_nightly_red(directory, result)
        try:
            items = _nightly_diagnostics([line for job in type_failures for line in job.output.splitlines()], repo)
            members = staff.snapshot()
            by_unit, unknown = _nightly_authors(repo, commit, staff.StaffId(owner), members, items)
            target: tuple[staff.StaffRow, list[NightlyUnitDiagnostic]] | None = None
            if directory is not None:
                if by_unit:
                    unit, own = max(by_unit.values(), key=lambda entry: len(entry[1]))
                    del by_unit[unit.id]
                    target = unit, own + unknown
                else:
                    target = _nightly_fix_unit(members), unknown
        except (GateRefused, OSError, ValueError, staff.StaffRefused) as error:
            print(f"Nightly result {identity}: {error}", file=sys.stderr)
            details.append(str(error))
        else:
            if directory is not None and target is not None:
                unit, own = target
                assigned = unit.name
                delivered = _assign_nightly_fix(directory, result, unit, own)
                details.append(f"Sent to {unit.name}:" if delivered else f"Could not send to {unit.name}:")
                details.extend(item.text for item in own)
            with cancellation.deferred_stops():
                for author, diagnostics in by_unit.values():
                    cancellation.check()
                    delivered = _send_nightly_notice(author, identity,
                        "The nightly type check is red on your change. Fix it in your next phase.\n"
                        + _nightly_diagnostic_text(diagnostics))
                    details.append(f"Sent to {author.name}:" if delivered else f"Could not send to {author.name}:")
                    details.extend(item.text for item in diagnostics)
    _ = tell_nightly_red(args, tree, failed_jobs, type_failures=type_failures, author_notices=details,
                         result_id=identity if daily else "", assigned=assigned, types_only=types_only)


def _run_types_only(args: GateArguments, repo: Path, target: Callable[[], GateTarget]) -> GateRun:
    """Run the type check on the assigned target."""
    from scripts.build_queue import first_step
    from scripts.build_queue.step_estimator import NIGHTLY_TYPE_DIRS

    def run_types(assigned: GateTarget) -> GateRun:
        try:
            return run_gate_suites(repo, NIGHTLY_TYPE_DIRS, module_time_limit_s=args.module_time_limit_s,
                                   full=True, gate_job=args.gate_job, target=assigned, nightly_types=True,
                                   types_only=True, daily_limit=daily_limit_scope(args.daily_limit_words))
        except (GatePlacementIncomplete, NightlyTypeCheckNotRun):
            raise
        except (GateRefused, first_step.FirstStepRefused, OSError, subprocess.SubprocessError) as error:
            print(f"Type check runner failed: {error}", flush=True)
            return GateRun((GateJobResult("runner", "suite-run", 1, 0, str(error),
                                          kind=GateJobKind.RUNNER_FAILURE),), 0, 0)

    with gate_cleanup_scope() as cleanup:
        assigned = cleanup.enter_context(gate_suite_target(args, repo, target()))
        return run_on_gate_target(assigned, run_types)


class NightlyTypeCheckNotRun(GateRefused):
    """The queue could not obtain a type check result."""


def type_check(args: GateArguments, repo: Path, target: Callable[[], GateTarget]) -> int:
    """Run the type check and report the result when the caller requests nightly reporting."""
    if not args.nightly_report:
        return 0 if _run_types_only(args, repo, target).passed else 1

    from scripts.production import nightly_run
    has_result = False
    try:
        commit = checked_git(repo, "rev-parse", "HEAD")
        tree = checked_git(repo, "rev-parse", "HEAD^{tree}")
        owner = nightly_owner(args)
        run = _run_types_only(args, repo, target)
        has_result = True
        if run.passed:
            return 0
        report_nightly_red(args, repo, commit, tree, run, owner, types_only=True)
        return 1
    except GatePlacementIncomplete:
        # The copies wrapper places the run again, so this is no end of the run.
        raise
    except (Exception, KeyboardInterrupt) as error:
        if not has_result:
            reason = GateRefused("interrupted by SIGINT") if isinstance(error, KeyboardInterrupt) else error
            nightly_run.tell_not_run(args.merge_branch, args.production, nightly_run.not_run_reason(reason))
        raise


def nightly_git(repo: Path, *arguments: str) -> str:
    from scripts.production import nightly_run
    return nightly_run.git(repo, *arguments)


def _nightly_unit(args: GateArguments) -> str:
    """Use the production's merge unit or the nightly role."""
    from scripts.production import showrunners
    from scripts.production import staff
    if args.unit:
        return admission_records.checked_owner(args.unit)
    if not args.production:
        raise GateRefused("nightly needs --unit or --production")
    record = staff.snapshot()
    try:
        owner = showrunners.owner_for(args.production, record)
    except ValueError as error:
        raise GateRefused(str(error)) from error
    units = [unit for unit in record.find(kind="unit", parent=owner.id)
             if unit.unit_type == staff.UnitDetails("merge")
             and not isinstance(unit.worktree, staff.RemovedWorktree)
             and not isinstance(unit.doc, staff.WrappedDoc)]
    if not units:
        return "nightly"
    if len(units) > 1:
        raise GateRefused(f"{owner.name}: the production record has multiple merge units. Pass --unit.")
    return admission_records.checked_owner(str(units[0].id))


@contextmanager
def _stop_nightly_child_on_error(child: subprocess.Popen[bytes] | process_supervisor.ManagedProcess[str]) -> Generator[None]:
    try:
        yield
    except BaseException as error:
        if child.returncode is None:
            signum = signal.SIGINT if isinstance(error, KeyboardInterrupt) else signal.SIGTERM
            if isinstance(child, process_supervisor.ManagedProcess):
                child.send_group_signal(signum)
            else:
                with suppress(ProcessLookupError):
                    process_group.send_process_group(child.pid, signum)
            _ = child.wait()
        raise


def run_nightly_child(command: Sequence[str], clone: Path, child_start: NightlyChild, *,
                      prepared: bool) -> subprocess.CompletedProcess[str]:
    """Record when the child takes responsibility for the result."""
    from scripts.build_queue import first_step
    from scripts.copies import copies

    child_start.state = NightlyChildState.NOT_STARTED
    child_start.placement_failure = ""
    child: subprocess.Popen[bytes] | process_supervisor.ManagedProcess[str] | None = None
    with ExitStack() as handshake:
        with cancellation.deferred_stops():
            read_fd, write_fd = os.pipe()
            _ = handshake.callback(os.close, read_fd)
            confirm = handshake.enter_context(os.fdopen(write_fd, "wb", buffering=0))
            os.set_blocking(read_fd, False)
        try:
            with ExitStack() as running:
                with cancellation.deferred_stops():
                    environment = {**os.environ, _NIGHTLY_START_FD_ENV: str(write_fd)}
                    descriptors = (*copies.COMMAND_LOCKS.get(), write_fd)
                    if prepared:
                        child = running.enter_context(copies.start_prepared_gate(
                            command, cwd=clone, environment=environment, descriptors=descriptors))
                    else:
                        child = subprocess.Popen(command, cwd=clone, env=environment,
                                                 start_new_session=True, pass_fds=descriptors)
                    _ = running.enter_context(_stop_nightly_child_on_error(child))
                    child_start.state = NightlyChildState.STARTED
                    confirm.close()
                status = child.wait()
        finally:
            relinquished = (prepared and child is not None and child.returncode is not None
                            and first_step.is_gate_placement_exit(child.returncode))
            if child_start.state is NightlyChildState.STARTED:
                with suppress(BlockingIOError):
                    message = os.read(read_fd, select.PIPE_BUF)
                    if message.startswith(b"1"):
                        if relinquished:
                            child_start.placement_failure = message[1:].decode(errors="replace")
                        else:
                            child_start.state = NightlyChildState.OWNED
    return subprocess.CompletedProcess(command, status)


def launch_nightly(args: GateArguments) -> int:
    """Hold the tested copy until its gate process exits."""
    from scripts.build_queue import first_step
    from scripts.copies import copies
    from scripts.production import nightly_run
    child_start = NightlyChild()
    status: int | None = None
    prepared = False
    placement_failure = ""

    def report_not_run(reason: BaseException) -> None:
        if not _GATE_RECEIVED_SIGTERM.get():
            try:
                nightly_run.tell_not_run(args.merge_branch, args.production, nightly_run.not_run_reason(reason))
            finally:
                _sweep_nightly_build_folders()

    try:
        unit = _nightly_unit(args)
    except KeyboardInterrupt:
        report_not_run(GateRefused("interrupted by SIGINT"))
        raise

    try:
        replaces = copies.replaced_runs(os.environ.pop(copies.NIGHTLY_REPLACES_ENV, "").split())
        repo = Path(args.repo).expanduser().resolve()
        with scratch.copy_lock(repo), admission_records.default_owner(unit):
            _ = nightly_git(repo, "check-ref-format", f"refs/heads/{args.merge_branch}")
            _ = nightly_git(repo, "fetch", "origin",
                            f"+refs/heads/{args.merge_branch}:refs/remotes/origin/{args.merge_branch}")
            commit = checked_git(repo, "rev-parse", f"refs/remotes/origin/{args.merge_branch}")
            with copies.standing(unit, repo, copies.CommittedSource(commit), step="test-nightly",
                                 hold_command=True) as clone:
                script = clone / "scripts/production/gate.py"
                if not script.is_file():
                    raise GateRefused(f"Nightly gate script not found: {script}")
                command = [str(python_shim(clone)), str(script)]
                words = iter(args.command[1:])
                for word in words:
                    flag, equals, _ = word.partition("=")
                    if flag in ("--repo", "--checkout"):
                        if not equals:
                            _ = next(words, None)
                    else:
                        command.append(word)
                command.extend(("--repo", str(clone), "--nightly-copy-commit", commit))
                targets = gate_placement_targets(args, clone, prepare_handoff=True)
                prepared = bool(targets.names)

                run = partial(run_nightly_child, command, clone, child_start, prepared=prepared)

                if prepared:
                    with (admission_client.declared_step(admission_records.StepPlan(1, 1)),
                          first_step.admitted_run(args.command, clone, targets=targets, replaces=replaces) as admitted):
                        admitted.handoff(clone)
                        result = admitted.run_gate(run)
                        status = result.returncode
                        if result.stderr:
                            _ = sys.stderr.write(result.stderr)
                        if first_step.is_gate_placement_exit(status):
                            placement_failure = "\n".join(filter(None, (child_start.placement_failure, result.stderr)))
                            if not placement_failure:
                                placement_failure = f"The queue ended the nightly with status {status}"
                else:
                    status = run().returncode
    except (Exception, KeyboardInterrupt) as error:
        if status is None or isinstance(error, KeyboardInterrupt):
            if child_start.state is not NightlyChildState.OWNED:
                reason = GateRefused("interrupted by SIGINT") if isinstance(error, KeyboardInterrupt) else error
                report_not_run(reason)
            raise
        print(f"Nightly copy cleanup failed: {error}", file=sys.stderr, flush=True)
    assert status is not None
    status = status if status >= 0 else 128 - status
    if placement_failure:
        report_not_run(GateRefused(placement_failure))
    elif child_start.state is not NightlyChildState.OWNED:
        reason = f"The nightly child exited with status {status} before it confirmed startup"
        if prepared:
            reason += ". The fetched gate did not confirm the placement handoff."
            status = status or 1
        report_not_run(GateRefused(reason))
    return status


def nightly(args: GateArguments, clone: Path) -> int:
    """Run the nightly from the checkout that contains this gate."""
    from scripts.build_queue.step_estimator import NIGHTLY_TYPE_DIRS
    from scripts.build_queue import first_step
    from scripts.production import nightly_run
    commit = checked_git(clone, "rev-parse", "HEAD")
    if commit != args.nightly_copy_commit:
        raise GateRefused(f"Nightly checkout HEAD is {commit}, expected {args.nightly_copy_commit}")
    # List 2607 plan A: the nightly run is the second check of the change record count on all of main.
    from scripts.production import change_record_alert
    change_record_alert.check(clone)
    run: GateRun | None = None
    has_result = False
    owns_nightly = False
    parent_retries = args.prepared_copy and bool(os.environ.get(_NIGHTLY_START_FD_ENV))
    confirm: BinaryIO | None = None
    pending_red_notices: list[Callable[[], None]] = []

    def record_test_marker(run: GateRun, tree: str) -> None:
        marker = gate_state_dir() / "full-required"
        type_failures, failed = nightly_failures(run)
        if failed or not type_failures:
            marker.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=marker.parent, delete=False) as output:
                pending = Path(output.name)
                try:
                    _ = output.write(json.dumps({"tree": tree, "at": datetime.now(UTC).isoformat(),
                                                  "failed_modules": failed}) + "\n")
                    output.close()
                    _ = pending.replace(marker)
                finally:
                    pending.unlink(missing_ok=True)
        else:
            marker.unlink(missing_ok=True)

    def report_red(run: GateRun, tree: str, owner: str) -> None:
        nonlocal has_result
        has_result = True
        report_nightly_red(args, clone, commit, tree, run, owner)
        record_main_red(clone, run, owner_told=True)

    try:
        with cancellation.deferred_stops():
            if descriptor := os.environ.get(_NIGHTLY_START_FD_ENV, ""):
                confirm = os.fdopen(int(descriptor), "wb", buffering=0)
                if not os.environ.get(waits.WAIT_RESUME_ENV):
                    _ = confirm.write(b"1")
            owns_nightly = True
        tree = checked_git(clone, "rev-parse", "HEAD^{tree}")
        owner = nightly_owner(args)

        def keep_failed_tests(outcome: GateRun) -> None:
            record_test_marker(outcome, tree)
            pending_red_notices.append(partial(report_red, outcome, tree, owner))

        daily_limit = daily_limit_scope(args.daily_limit_words)
        try:
            resume_file = gate_resume_file(".nightly-tests")
            if resume_file is not None and resume_file.is_file():
                from scripts.aws_target.gate_box import decode_run

                type_args = nightly_type_arguments(args.gate_job, daily_limit)
                resumed = read_resumed_gate_admission(type_args, clone)
                if resumed is None:
                    raise GateAssignmentRefused("The nightly type check has no saved queue request")
                tests = decode_run(cast(object, json.loads(resume_file.read_text())))
                run = finish_nightly_types(tests, clone, NIGHTLY_TYPE_DIRS, args.module_time_limit_s, args.gate_job,
                                           daily_limit, keep_failed_tests=keep_failed_tests, resumed=resumed)
            else:
                with gate_suite_target(args, clone, checked_gate_target(args)) as assigned:
                    run = run_on_gate_target(assigned, lambda current: run_gate_suites(
                        clone, NIGHTLY_TYPE_DIRS, module_time_limit_s=args.module_time_limit_s, full=True,
                        gate_job=args.gate_job, target=current, nightly_types=True,
                        daily_limit=daily_limit, keep_failed_tests=keep_failed_tests))
        except (GatePlacementIncomplete, NightlyTypeCheckNotRun):
            raise
        except (GateRefused, first_step.FirstStepRefused, OSError, subprocess.SubprocessError) as error:
            print(f"Nightly suite runner failed: {error}", flush=True)
            run = GateRun((GateJobResult("runner", "suite-run", 1, 0, str(error),
                                        kind=GateJobKind.RUNNER_FAILURE),), 0, 0)
        if run.passed:
            (gate_state_dir() / "full-required").unlink(missing_ok=True)
            has_result = True
            record_main_red(clone, run)
            return 0
        record_test_marker(run, tree)
        report_red(run, tree, owner)
        return 1
    except SystemExit:
        if not has_result and pending_red_notices:
            pending_red_notices[-1]()
        raise
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, GatePlacementIncomplete) and parent_retries:
            owns_nightly = False
            if confirm is not None:
                with suppress(OSError):
                    _ = confirm.write(str(error).encode()[:select.PIPE_BUF - 1])
            raise
        if owns_nightly and run is None and not has_result:
            if pending_red_notices:
                pending_red_notices[-1]()
            else:
                reason = GateRefused("interrupted by SIGINT") if isinstance(error, KeyboardInterrupt) else error
                nightly_run.tell_not_run(args.merge_branch, args.production, nightly_run.not_run_reason(reason))
        raise
    finally:
        if confirm is not None:
            _ = os.environ.pop(_NIGHTLY_START_FD_ENV, None)
            with suppress(OSError):
                confirm.close()
        if owns_nightly and not _GATE_RECEIVED_SIGTERM.get():
            _sweep_nightly_build_folders()


def add_suite_arguments(parser: argparse.ArgumentParser, *, repo_default: str) -> None:
    _ = parser.add_argument("--repo", "--checkout", default=repo_default)
    _ = parser.add_argument("--module-time-limit-s", type=float, default=DEFAULT_MODULE_TIME_LIMIT_S,
                            help="stop a module after this many seconds (default: 1800). "
                                 + "Named modules on natedev have no time limit. "
                                 + "Named modules on mac-linux use run.time_limit_seconds.")
    _ = parser.add_argument("--full", action="store_true", help="run all test modules even with a certified base")
    _ = parser.add_argument("--module", action="append", default=[], dest="modules",
                            help="run only this suite/module with shared admission or the parent's reservation")


def combine_gate_runs(first: GateRun, second: GateRun, *, seconds: float) -> GateRun:
    reports = "\n".join(filter(None, (first.time_limit_report, second.time_limit_report)))
    return GateRun(first.jobs + second.jobs, seconds, max(first.peak_memory_mib, second.peak_memory_mib),
                   selection_certified=True,
                   executions=(first.executions or first.jobs) + (second.executions or second.jobs),
                   time_limit_report=reports)


@dataclass(frozen=True)
class NoGateAssignment:
    """The caller supplied no placement file."""


NO_GATE_ASSIGNMENT = NoGateAssignment()


class LocalGateTarget(str):
    """Run here under existing admission and retain the displayed target name."""


@dataclass(frozen=True)
class MacLinuxAssignment:
    """A checked Mac Linux guest assignment. The guest route consumes its launch permission."""
    assignment: placement.PlacementAssignment


@dataclass(frozen=True)
class AwsGateAssignment:
    """A checked AWS scaler assignment."""

    assignment: placement.PlacementAssignment


class ParentGateAssignment:
    """Use the placement and resources of an active parent gate."""


GateTarget = (str | LocalGateAssignment | MacLinuxAssignment | AwsGateAssignment
              | ParentGateAssignment | NoGateAssignment)


class GateAssignmentRefused(GateRefused):
    """The gate could not verify the placement supplied by the caller."""


@dataclass(frozen=True)
class DirectGatePlacement:
    """The gate owns the queue request and can take replacement assignments."""

    admission: first_step.FirstStepAdmission
    check_target: Callable[[], GateTarget]


def run_on_gate_target[T: (int, GateRun)](target: GateTarget | DirectGatePlacement, run: Callable[[GateTarget], T]) -> T:
    if not isinstance(target, DirectGatePlacement):
        return run(target)

    outcomes: list[T | GatePlacementIncomplete] = []

    def attempt() -> subprocess.CompletedProcess[str]:
        try:
            value = run(target.check_target())
        except GatePlacementIncomplete as error:
            outcomes.append(error)
            return subprocess.CompletedProcess((), error.status, stderr=f"{error}\n")
        outcomes.append(value)
        return subprocess.CompletedProcess((), value if isinstance(value, int) else 0)

    result = target.admission.run_gate(attempt, settlement_request_failure="Cannot request launch settlement.")
    outcome = outcomes[-1]
    if isinstance(outcome, GatePlacementIncomplete):
        detail = (result.stderr or "").rstrip()
        if not detail or detail == str(outcome):
            raise outcome
        message = detail if detail.startswith(f"{outcome}\n") else f"{outcome}\n{detail}"
        raise type(outcome)(message) from outcome
    if result.stderr:
        _ = sys.stderr.write(result.stderr)
    return outcome


DIRECT_GATE_TARGETS_ONLY = "direct gates require the local target or a Mac Linux guest"


def gate_placement_targets(args: GateArguments, source: Path, *, prepare_handoff: bool = False
                           ) -> placement.GateTargets:
    """Select targets that can run the gate with its handoff status."""
    from scripts.build_queue import first_step
    from scripts.build_targets.gate_targets import gate_reason_labels, is_claude_gate_source, parent_reservation

    requested = first_step.gate_targets(args.command, source)
    flag = gate_local_only_flag(args.command)
    if not requested.names:
        if (flag is None and isinstance(parent_reservation(args.command), admission_wire.NoParentReservation)
                and is_claude_gate_source(source)):
            raise GateAssignmentRefused("The Claude gate has no queue targets")
        return requested
    if flag is not None:
        return first_step.restrict_local_gate_targets(requested, flag)
    if args.prepared_copy or prepare_handoff:
        return requested
    targets = first_step.direct_gate_targets(requested.names)
    if not targets:
        configured = " or ".join(first_step.direct_gate_targets())
        raise GateAssignmentRefused(f"Direct gates require {configured}" if configured
                                    else "Direct gates require the local target or a Mac Linux guest")
    return requested.restrict(targets, DIRECT_GATE_TARGETS_ONLY, retained_labels=gate_reason_labels(targets))


@contextmanager
def gate_suite_target(args: GateArguments, source: Path, target: GateTarget) -> Generator[GateTarget | DirectGatePlacement]:
    """Keep the placement for the test checkout until the suites end."""
    from scripts.build_queue import first_step
    if not isinstance(target, NoGateAssignment):
        resumed = read_resumed_gate_admission(args, source) if isinstance(target, AwsGateAssignment) else None
        if resumed is None:
            yield target
        else:
            with gate_target_from_admission(args, source, resumed.targets, resumed_gate_scope(resumed)) as assigned:
                yield assigned
        return
    targets = gate_placement_targets(args, source)
    if not targets.names:
        if args.prepared_copy or args.tests_only or args.affected or args.types_only:
            raise GateAssignmentRefused("The gate has no queue placement")
        yield LocalGateTarget(placement.LOCAL_GATE_REASON_LABEL)
        return
    admission = first_step.admitted_run(args.command, source, targets=targets, no_handoff=not args.prepared_copy)
    with gate_target_from_admission(args, source, targets, admission) as assigned:
        yield assigned


@dataclass(frozen=True)
class ResumedGateAdmission:
    admission: first_step.FirstStepAdmission
    targets: placement.GateTargets


def gate_resume_file(suffix: str) -> Path | None:
    if os.environ.get(waits.WAIT_RESUME_ENV) and (filename := os.environ.get("BUILDLOG_PLACEMENT_FILE")):
        assignment = Path(filename)
        return assignment.with_name(assignment.name + suffix)
    return None


def read_resumed_gate_admission(args: GateArguments, source: Path) -> ResumedGateAdmission | None:
    """Read the original request if this process owns the resumed placement."""
    from scripts.build_queue import first_step

    request_file = gate_resume_file(".gate-request")
    if request_file is None:
        return None
    assignment_file = Path(os.environ["BUILDLOG_PLACEMENT_FILE"])
    try:
        grant = admission_wire.read_assignment(assignment_file)
        assignment = grant.assignment
        if assignment.owner.pid != os.getpid():
            return None
        request = admission_wire.parse_request(request_file.read_bytes())
    except (OSError, ValueError, admission_wire.AdmissionUnavailable) as error:
        raise GateAssignmentRefused(f"Cannot read the resumed gate request. {error}") from error
    if (not isinstance(request, admission_wire.PlacementRequest)
            or request.constraints.command != tuple(args.command)
            or request.constraints.repository != str(source)
            or not first_step.assignment_matches_request(assignment, request)):
        raise GateAssignmentRefused("The saved gate request does not match the resumed command and assignment")
    targets = request.identity.gate_targets
    if targets is None:
        names = tuple(dict.fromkeys(candidate.destination.target for candidate in request.constraints.candidates))
        targets = placement.GateTargets(names, ())
    position = CopyQueuePosition(assignment.episode, assignment.since)
    owned = first_step.OwnedGatePlacement(grant, request)
    return ResumedGateAdmission(first_step.FirstStepAdmission(position, owned, assignment_file), targets)


@contextmanager
def resumed_gate_scope(resumed: ResumedGateAdmission) -> Generator[first_step.FirstStepAdmission]:
    """Release the queue placement that this process owned before the wait."""
    from scripts.build_queue import first_step

    admitted = resumed.admission
    try:
        yield admitted
    finally:
        if admitted.preserve_exit_status:
            first_step.close_gate_preserving_status(admitted.close)
        else:
            admitted.close()


@contextmanager
def gate_target_from_admission(args: GateArguments, source: Path, targets: placement.GateTargets,
                               admission: AbstractContextManager[first_step.FirstStepAdmission]
                               ) -> Generator[GateTarget | DirectGatePlacement]:
    from scripts.build_queue import first_step

    with gate_cleanup_scope() as cleanup:
        _ = cleanup.enter_context(admission_client.declared_step(admission_records.StepPlan(1, 1)))
        admitted = cleanup.enter_context(admission)
        grant = admitted.grant
        if not isinstance(grant, first_step.GatePlacement):
            raise GateAssignmentRefused("The queue returned no gate placement")
        if not args.prepared_copy and grant.grant.assignment.destination.target not in targets.names:
            raise GateAssignmentRefused("The queue returned a target outside the gate request")
        admitted.handoff(source)
        mode = SuiteMode.TARGETED if args.affected else SuiteMode.GATE
        checked_source = source if (args.tests_only or args.affected or args.types_only
                                    or args.nightly_copy_commit is not None) else None

        def check_target() -> GateTarget:
            grant = admitted.grant
            if not isinstance(grant, first_step.GatePlacement):
                raise GateAssignmentRefused("The queue returned no gate placement")
            if grant.grant.assignment.destination.target not in targets.names:
                raise GateAssignmentRefused("The queue returned a target outside the gate request")
            placed = current_gate_placement(mode, args.gate_job, source=checked_source)
            if isinstance(placed, NoGateAssignment):
                raise GateAssignmentRefused("The queue returned no gate placement")
            if placed != grant.grant:
                raise GateAssignmentRefused("The gate placement changed after handoff")
            target = placement_target(placed)
            if isinstance(target, AwsGateAssignment) and isinstance(grant, first_step.OwnedGatePlacement):
                path = admitted.assignment_file
                write_text_atomic(path.with_name(path.name + ".gate-request"),
                                  admission_wire.encode_request(grant.request), new_file_mode=0o600)
            return target

        if isinstance(admitted.grant, first_step.OwnedGatePlacement):
            yield DirectGatePlacement(admitted, check_target)
        else:
            yield check_target()


def checked_gate_target(args: GateArguments) -> GateTarget:
    """Check the assignment once, when the gate starts, before any merge, hold wait or run.

    A mode that cannot route takes only a local assignment.
    Keep the local grant through the handoff and the suite run.
    """
    from scripts.build_queue import first_step
    from scripts.build_targets.gate_targets import local_only_reason

    source = (Path(__file__).resolve().parents[2] if args.nightly_copy_commit is not None
              else Path(args.repo).expanduser().resolve() if args.affected or args.tests_only or args.types_only
              else None)
    placed = current_gate_placement(SuiteMode.TARGETED if args.affected else SuiteMode.GATE, args.gate_job, source=source)
    target = placement_target(placed)
    if isinstance(target, AwsGateAssignment) and not args.prepared_copy:
        raise GateAssignmentRefused("A direct gate cannot take an AWS assignment")
    flag = gate_local_only_flag(args.command)
    if flag is not None and not isinstance(placed, NoGateAssignment) and placed.assignment.destination.provider != "local":
        reason = local_only_reason(flag, first_step.local_gate_name())
        raise GateAssignmentRefused(f"{reason} and cannot take the {placed.assignment.destination.target} assignment")
    if isinstance(target, NoGateAssignment) and args.prepared_copy and source is not None:
        with suppress(build_folders.InvalidFolderForm):
            if build_folders.repo_word(source) != "claude":
                # Other repositories use the local copy admission.
                return LocalGateTarget(placement.LOCAL_GATE_REASON_LABEL)
    return target


def placement_target(
        placed: admission_wire.Assignment | admission_wire.LocalPlacementGranted | NoGateAssignment,
) -> GateTarget:
    """Return the target of a checked placement."""
    if isinstance(placed, NoGateAssignment):
        return placed
    destination = placed.assignment.destination
    if placement.is_saved_gate_guest_destination(destination):
        return MacLinuxAssignment(placed.assignment)
    if destination.provider == "scaler":
        return AwsGateAssignment(placed.assignment)
    if destination.provider == "local":
        if isinstance(placed, admission_wire.LocalPlacementGranted):
            sidecar = os.environ.get("BUILDLOG_PLACEMENT_SIDECAR")
            if not sidecar:
                raise GateAssignmentRefused("The local gate placement has no progress sidecar")
            return LocalGateAssignment(placed.grant, placed.assignment.owner, Path(sidecar))
        return LocalGateTarget(destination.target)
    raise GateAssignmentRefused(f"The gate does not support the assigned provider {destination.provider}")


def release_local_gate(assignment: LocalGateAssignment, status: int) -> None:
    from scripts.build_queue.queue_place import release_place
    grant = assignment.grant
    try:
        ended = release_place(grant.reservation, status, grant.cleanup_timing)
    except (OverflowError, ValueError, OSError, admission_wire.AdmissionUnavailable) as error:
        raise GateAssignmentRefused(f"Cannot end the local gate reservation: {error}") from error
    if isinstance(ended, admission_wire.Refused):
        raise GateAssignmentRefused(f"Cannot end the local gate reservation: {ended.reason}")


def current_gate_placement(mode: SuiteMode, gate_job: StepJob | GateJobNotRecorded, *, source: Path | None = None
                           ) -> admission_wire.Assignment | admission_wire.LocalPlacementGranted | NoGateAssignment:
    """Return the queue assignment for this gate after the queue confirms it. This changes no queue state."""
    from scripts.build_hold import build_hold
    from scripts.build_queue import first_step
    path = os.environ.get("BUILDLOG_PLACEMENT_FILE")
    if path is None:
        return NO_GATE_ASSIGNMENT
    if not path:
        raise GateAssignmentRefused("BUILDLOG_PLACEMENT_FILE is empty")
    try:
        placed = admission_wire.read_assignment(Path(path))
        saved = placed.assignment
    except (OverflowError, ValueError, OSError, admission_wire.AdmissionUnavailable) as error:
        raise GateAssignmentRefused(f"Cannot read the gate placement file {path!r}: {error}") from error
    if saved.episode != os.environ.get("BUILDLOG_PLACEMENT_EPISODE"):
        raise GateAssignmentRefused("The placement episode does not match BUILDLOG_PLACEMENT_EPISODE")
    if not isinstance(gate_job, StepJob):
        raise GateAssignmentRefused("The placement has no recorded gate job to verify")
    owner = saved.owner
    identity = build_hold.ProcessIdentity(owner.pid, owner.start_time)
    pid = os.getpid()
    if owner.host != host_name() or identity not in build_hold.caller_processes(build_hold.PROC_ROOT, pid):
        raise GateAssignmentRefused("The placement owner is not this process or a live ancestor")
    if (owner.pid != pid and gate_job != gate_job_from_process(
            mode.value, build_hold.PROC_ROOT / str(owner.pid), start_time=owner.start_time)):
        raise GateAssignmentRefused("The placement owner's command does not match this gate job")
    try:
        status = admission_client.placement_status(saved.episode, saved.attempt).status
    except (OverflowError, ValueError, OSError, admission_wire.AdmissionUnavailable) as error:
        raise GateAssignmentRefused(f"Cannot query the gate placement status: {error}") from error
    if isinstance(status, admission_wire.UnknownPlacementStatus):
        raise GateAssignmentRefused("The queue does not know the gate placement attempt")
    if status.assignment != saved:
        raise GateAssignmentRefused("The queue assignment does not match the gate placement file")
    if isinstance(status.state, placement.ClosedAssignment):
        raise GateAssignmentRefused(f"The gate placement attempt is stale: {status.state.reason}")
    if source is not None and (mismatch := first_step.source_mismatch(saved, source)) is not None:
        raise GateAssignmentRefused(f"The requested source does not match the gate placement source: {mismatch}")
    return placed


class MacLinuxGateRefused(GateRefused):
    """The assigned Mac Linux guest could not complete the gate."""


class AwsGateTookNoRun(GateTookNoRun):
    """The AWS gate declined before launch."""


class GateSettlementPending(GateResultUnknown):
    """The gate attempt still needs settlement proof."""


class AwsGateLaunchPending(GateSettlementPending):
    """The AWS gate launch has no settlement proof."""


class MacLinuxTookNoRun(GateTookNoRun):
    """The assigned Mac Linux guest did not start the tests."""


def reached_origin_main(repo: Path, merged: str) -> bool:
    """Whether origin main may hold the merge: True when it does, and when origin cannot be read."""
    from scripts.production import change_review

    fetched = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", "main"],
                             capture_output=True, text=True, check=False)
    if fetched.returncode != 0:
        return True
    return change_review.on_main(repo, merged)


def raise_gate_cleanup_failure(error: GatePlacementIncomplete, cleanup_error: Exception, action: str) -> NoReturn:
    detail = str(cleanup_error) or type(cleanup_error).__name__
    raise type(error)(f"{error}\n{action} failed. {detail}") from cleanup_error


@contextmanager
def gate_cleanup_scope(*scopes: AbstractContextManager[object]) -> Generator[ExitStack]:
    """Keep the placement error through the exits of the scopes."""
    placement_error: GatePlacementIncomplete | None = None
    try:
        with ExitStack() as cleanup:
            for scope in scopes:
                _ = cleanup.enter_context(scope)
            try:
                yield cleanup
            except GatePlacementIncomplete as error:
                placement_error = error
                raise
    except Exception as cleanup_error:
        if placement_error is not None and cleanup_error is not placement_error:
            if isinstance(cleanup_error, GatePlacementIncomplete) and cleanup_error.status == placement_error.status:
                raise
            previous = cleanup_error.__context__
            if isinstance(previous, GatePlacementIncomplete) and previous.status == placement_error.status:
                placement_error = previous
            raise_gate_cleanup_failure(placement_error, cleanup_error, "Gate cleanup")
        raise


class GuestNotStartedOutcome(Protocol):
    @property
    def reason(self) -> str: ...

    @property
    def settlement_required(self) -> bool: ...

    @property
    def retry_before_settlement(self) -> bool: ...


class GuestToolSettings(Protocol):
    def command(self, shell: str) -> tuple[str, ...]: ...


class AssignedCloudGateRoute(Protocol):
    """Run AWS tests and identify the checked-out tree."""

    def working_tree(self, repo: Path) -> tuple[str, set[str]]: ...

    def route(self, repo: Path, *, mode: SuiteMode, full: bool,
              module_time_limit_s: float, selected: AllModules | TreeSelection,
              gate_job: StepJob | GateJobNotRecorded, type_dirs: Sequence[str],
              assignment: placement.PlacementAssignment, daily_limit: DailyLimitScope) -> GateRun | str: ...


class MacLinuxGateRoute(Protocol):
    """Run the tests and type checks in the Mac Linux guest."""

    GuestEndUnproven: type[RuntimeError]

    def route(self, repo: Path, *, mode: SuiteMode, full: bool,
              module_time_limit_s: float | None, selected: AllModules | TreeSelection,
              record: RecordSelection | NoGateRecord, gate_job: StepJob | GateJobNotRecorded,
              type_dirs: Sequence[str], assignment: placement.PlacementAssignment
              ) -> GateRun | GuestNotStartedOutcome | GuestGateBlocked | str: ...

    def new_run_settings(self) -> GuestToolSettings | GuestNotStartedOutcome | str: ...


# The Mac SSH hop gives exit status 0 for each command, so the guest prints this word when it finds the tools.
# The guest installs natedev's basedpyright with uv for each run; a set GATE_BASEDPYRIGHT names the tool to use instead.
GUEST_TYPE_TOOLS_FOUND = 'type-tools-found'
GUEST_TYPE_TOOLS_PROBE = ('command -v "${GATE_UV:-uv}" >/dev/null && '
                          + '{ [ -z "${GATE_BASEDPYRIGHT:-}" ] || command -v "$GATE_BASEDPYRIGHT" >/dev/null; } && '
                          + f'echo {GUEST_TYPE_TOOLS_FOUND}')


def guest_has_type_tools(guest: MacLinuxGateRoute) -> bool:
    try:
        settings = guest.new_run_settings()
        if isinstance(settings, str) or not hasattr(settings, 'command'):
            return False
        command = cast(GuestToolSettings, settings).command(GUEST_TYPE_TOOLS_PROBE)
        found = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, timeout=30, check=False).stdout
        return GUEST_TYPE_TOOLS_FOUND in found.splitlines()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def write_gate_claim_failure(failure: admission_wire.ClaimFailure) -> None:
    """Write the claim failure beside the assignment file."""
    path = Path(os.environ["BUILDLOG_PLACEMENT_FILE"])
    write_text_atomic(path.with_name(path.name + CLAIM_FAILURE_SUFFIX), admission_wire.encode_request(failure))


def has_type_check(run: GateRun) -> bool:
    return any(job.kind is GateJobKind.TYPE_CHECK for job in run.jobs)


def nightly_type_arguments(gate_job: StepJob | GateJobNotRecorded, daily_limit: DailyLimitScope) -> GateArguments:
    branch = gate_job.branch if isinstance(gate_job, StepJob) else ""
    command = ("gate.py", "--types-only", "--merge-branch", branch)
    if isinstance(daily_limit, OutsideDailyLimit):
        command += (OUTSIDE_DAILY_LIMIT_FLAG, daily_limit.words)
    return GateArguments(command=command, types_only=True, gate_job=gate_job_for_command(command))


def run_queued_nightly_types(tests: GateRun, repo: Path, type_dirs: Sequence[str], module_time_limit_s: float,
                             gate_job: StepJob | GateJobNotRecorded, daily_limit: DailyLimitScope,
                             resumed: ResumedGateAdmission | None) -> GateRun:
    """Place a type check after the remote test run ends without one."""
    from scripts.build_queue import first_step
    from scripts.build_targets.gate_targets import gate_reason_labels

    args = nightly_type_arguments(gate_job, daily_limit)
    targets = (resumed.targets if resumed is not None
               else first_step.gate_targets(args.command, repo, registry_default=True))
    tried: set[str] = set()

    def run_types(assigned: GateTarget, assignment_file: Path | None) -> GateRun:
        if isinstance(assigned, AwsGateAssignment) and assignment_file is not None:
            from scripts.aws_target.gate_box import encode_run

            path = assignment_file.with_name(assignment_file.name + ".nightly-tests")
            write_text_atomic(path, json.dumps(encode_run(tests)), new_file_mode=0o600)
        run = run_gate_suites(repo, type_dirs, module_time_limit_s, full=True, target=assigned,
                              gate_job=args.gate_job, nightly_types=True, types_only=True,
                              daily_limit=daily_limit, place_missing_nightly_types=False)
        if isinstance(assigned, (MacLinuxAssignment, AwsGateAssignment)):
            tried.add(assigned.assignment.destination.target)
        return run

    while targets.names:
        admission = (resumed_gate_scope(resumed) if resumed is not None
                     else first_step.admitted_run(args.command, repo, targets=targets, inherit_placement=False))
        resumed = None
        with gate_target_from_admission(args, repo, targets, admission) as assigned:
            path = assigned.admission.assignment_file if isinstance(assigned, DirectGatePlacement) else None
            run = run_on_gate_target(assigned, lambda current: run_types(current, path))
        if has_type_check(run):
            return run
        remaining = tuple(name for name in targets.names if name not in tried)
        if remaining == targets.names:
            break
        targets = targets.restrict(remaining, "the target returned no type check",
                                   retained_labels=gate_reason_labels(remaining))
    raise NightlyTypeCheckNotRun("No target returned a nightly type check result")


def finish_nightly_types(outcome: GateRun, repo: Path, type_dirs: Sequence[str], module_time_limit_s: float,
                         gate_job: StepJob | GateJobNotRecorded, daily_limit: DailyLimitScope, *,
                         types_only: bool = False, keep_failed_tests: Callable[[GateRun], None] | None = None,
                         resumed: ResumedGateAdmission | None = None) -> GateRun:
    from scripts.build_queue import first_step

    if keep_failed_tests is not None and any(job.returncode and job.kind is GateJobKind.TEST_MODULE
                                            for job in outcome.jobs):
        keep_failed_tests(outcome)
    try:
        check = run_queued_nightly_types(outcome, repo, type_dirs, module_time_limit_s, gate_job, daily_limit, resumed)
    except (GateRefused, first_step.FirstStepRefused, OSError, subprocess.SubprocessError) as error:
        notice = f"Nightly type check did not run. {error}"
        if not types_only and not outcome.passed:
            print(notice, file=sys.stderr, flush=True)
            return outcome
        raise NightlyTypeCheckNotRun(notice) from error
    combined = combine_gate_runs(outcome, check, seconds=outcome.seconds + check.seconds)
    return replace(combined, tests_reused=outcome.tests_reused)


def run_gate_suites(repo: Path, type_dirs: Sequence[str] = (),
                    module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S, *,
                    source: Literal["tests-only", "checkpoint"] = "tests-only", full: bool = False,
                    mode: SuiteMode = SuiteMode.GATE,
                    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                    target: GateTarget, nightly_types: bool = False, named: Sequence[str] = (),
                    imports: tuple[str, ...] = (),
                    types_only: bool = False, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                    place_missing_nightly_types: bool = True,
                    keep_failed_tests: Callable[[GateRun], None] | None = None) -> GateRun:
    """Run the test selection on the assigned target. With types_only, run only the type check."""
    if isinstance(target, str) and not isinstance(target, LocalGateTarget):
        from scripts.build_queue.first_step import local_gate_name

        if target == local_gate_name():
            target = NO_GATE_ASSIGNMENT

    def run_local(types: Sequence[str]) -> GateRun:
        return run_suites(repo, types, module_time_limit_s, source=source, full=full, mode=mode)

    def cloud_route() -> AssignedCloudGateRoute:
        # Only a routed run imports cloud_gate_run. A named module run on natedev does not route, so it skips this cost.
        return cast(AssignedCloudGateRoute, cast(object, import_module('scripts.aws_target.cloud_gate_run')))

    def run_local_subset(paths: tuple[str, ...], types: Sequence[str]) -> GateRun:
        return run_suites(repo, types, module_time_limit_s, source=source, full=full,
                          mode=mode, selected=SelectedModules(paths))

    def finish_remote(outcome: GateRun, *, local_fallback: bool = True) -> GateRun:
        from scripts.build_targets.gate_targets import is_claude_gate_source

        if not type_dirs or outcome.time_limit_report or has_type_check(outcome):
            return outcome
        if nightly_types and is_claude_gate_source(repo):
            if not place_missing_nightly_types:
                return outcome
            return finish_nightly_types(outcome, repo, type_dirs, module_time_limit_s, gate_job, daily_limit,
                                        types_only=types_only, keep_failed_tests=keep_failed_tests)
        if not local_fallback:
            return outcome
        number = 1 if outcome.tests_reused or not outcome.jobs else 2
        with admission_client.declared_step(admission_records.StepPlan(number, number)):
            local = run_local_subset((), type_dirs)
        return combine_gate_runs(outcome, local, seconds=outcome.seconds + local.seconds)

    def run_cloud(assignment: placement.PlacementAssignment, selection: AllModules | TreeSelection,
                  _record: RecordSelection | NoGateRecord) -> GateRun:
        # The AWS box names its own record selection from the request mode.
        try:
            # The box installs the checker for the nightly and for a type check run.
            outcome = cloud_route().route(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                                          selected=selection, gate_job=gate_job,
                                          type_dirs=type_dirs if types_only or nightly_types else (),
                                          assignment=assignment, daily_limit=daily_limit)
        except AwsGateTookNoRun as error:
            claim = placement.assigned_claim_reference(assignment)
            try:
                write_gate_claim_failure(admission_wire.ClaimFailure(token_hex(16), assignment, str(error), claim))
            except (OSError, KeyError) as cleanup_error:
                raise_gate_cleanup_failure(error, cleanup_error, "AWS claim report")
            raise
        if isinstance(outcome, str):
            raise GateRefused(f"AWS gate failed: {outcome}")
        return finish_remote(outcome)

    def run_guest(assignment: placement.PlacementAssignment, selection: AllModules | TreeSelection,
                  record: RecordSelection | NoGateRecord) -> GateRun:
        guest = cast(MacLinuxGateRoute, cast(object, import_module("scripts.build_targets.mac_linux")))
        local_types = nightly_types and bool(type_dirs) and not guest_has_type_tools(guest)
        try:
            outcome = guest.route(repo, mode=mode, full=full,
                                  module_time_limit_s=None if named and not imports else module_time_limit_s,
                                  selected=selection, record=record, gate_job=gate_job,
                                  type_dirs=() if local_types else type_dirs,
                                  assignment=assignment)
        except guest.GuestEndUnproven as error:
            detail = ' '.join((str(error), *getattr(error, '__notes__', ())))
            raise GateSettlementPending(f'Mac Linux guest gate failed: {detail}') from error
        if isinstance(outcome, GuestGateBlocked):
            raise GateSettlementPending(f'Mac Linux guest gate blocked. {outcome.reason}')
        if isinstance(outcome, str):
            raise MacLinuxGateRefused(f"Mac Linux guest gate failed: {outcome}")
        if not isinstance(outcome, GateRun):
            if outcome.settlement_required and not outcome.retry_before_settlement:
                raise GateSettlementPending(f'Mac Linux guest gate blocked. {outcome.reason}. '
                                            + 'The queue did not confirm consumption for this launch claim.')
            reason = MAC_LINUX_START_UNCONFIRMED if outcome.retry_before_settlement else MAC_LINUX_NO_ANSWER
            failure = admission_wire.ClaimFailure(token_hex(16), assignment, reason)
            try:
                write_gate_claim_failure(failure)
            except (KeyError, OSError) as error:
                if not outcome.settlement_required:
                    raise
                raise GateSettlementPending(f'Mac Linux guest took no run. {outcome.reason}. '
                                            + f'Cannot save the placement refusal. {error}') from error
            raise MacLinuxTookNoRun(f"Mac Linux guest took no run: {outcome.reason}")
        first_failures = {(job.suite, job.module): job for job in reversed(outcome.executions)
                          if job.kind is GateJobKind.TEST_MODULE and job.returncode
                          and not (job.killed_for or job.tripwire_tripped or job.restart)}
        for job in outcome.jobs:
            if (job.kind is GateJobKind.TEST_MODULE and job.returncode == 0
                    and (first := first_failures.get((job.suite, job.module))) is not None):
                print(f"--- {job.suite}/{job.module} passed on rerun alone; first run exit={first.returncode} ---\n"
                      + indent_module_output(first.output), flush=True)
        if not outcome.passed:
            print("Mac Linux guest gate failed", file=sys.stderr, flush=True)
            if outcome.time_limit_report:
                print(outcome.time_limit_report, file=sys.stderr, flush=True)
            for job in outcome.jobs:
                if job.returncode:
                    first = first_failures.get((job.suite, job.module))
                    if first is not None and first != job:
                        print(f"--- {job.suite}/{job.module} first run exit={first.returncode} ---\n"
                              + indent_module_output(first.output), file=sys.stderr, flush=True)
                    print(f"--- {job.suite}/{job.module} exit={job.returncode} ---\n"
                          + indent_module_output(job.output), file=sys.stderr, flush=True)
        else:
            modules = sum(job.kind is GateJobKind.TEST_MODULE for job in outcome.jobs)
            minutes, seconds = divmod(round(outcome.seconds), 60)
            head = checked_git(repo, "rev-parse", "HEAD")[:10]
            print(f"Mac Linux guest gate passed: {modules} modules in {minutes} min {seconds} s (checkout HEAD {head})",
                  flush=True)
        return finish_remote(outcome, local_fallback=local_types)

    def run_routed(select: Callable[[RoutedGateTree, set[str]], GateRun]) -> GateRun:
        cloud = cloud_route()
        absent = [name for name in type_dirs if not (repo / name).exists()]
        if absent:
            raise GateRefused(f"type dirs not found under {repo}: {', '.join(absent)}")
        tree, dirty = read_gate_checkout(cloud, repo)
        routed = RoutedGateTree(repo, tree)
        token = ACTIVE_ROUTED_GATE_TREE.set(routed)
        try:
            run = select(routed, dirty)
            return finalize_gate(cloud, routed, run)
        except affected_modules.GraphError as error:
            raise GateRefused(str(error)) from error
        finally:
            ACTIVE_ROUTED_GATE_TREE.reset(token)

    match target:
        case LocalGateAssignment() as local_assignment:
            status = 1
            try:
                if imports:
                    run = run_named_modules(repo, named, mode, local_grant=local_assignment, imports=imports)
                elif named:
                    run = run_named_modules(repo, named, mode, local_grant=local_assignment)
                else:
                    run = run_routed(lambda _routed, _dirty: run_suites(
                        repo, type_dirs, module_time_limit_s, source=source, full=full, mode=mode,
                        local_grant=local_assignment, selected=NO_TEST_MODULES if types_only else ALL_MODULES))
                status = int(not run.passed)
                return run
            finally:
                release_local_gate(local_assignment, status)
        case ParentGateAssignment() as parent:
            if named or imports:
                selected = NamedModules(tuple(f"scripts/{name}" for name in named))
                limit = (gate_record.READ_GATE_TIME_LIMIT if imports
                         else gate_record.NoGateTimeLimit("named modules"))
                return run_suites(repo, mode=mode, machine=parent,
                                  selected=selected, imports=imports, time_limit=limit)
            return run_routed(lambda _routed, _dirty: run_suites(
                repo, type_dirs, module_time_limit_s, source=source, full=full, mode=mode,
                machine=parent, selected=NO_TEST_MODULES if types_only else ALL_MODULES))
        case LocalGateTarget() | NoGateAssignment():
            if named or imports:
                # The gate chose a local run. Use this choice for the named modules.
                token = GATE_CHOSE_NATEDEV.set(True)
                try:
                    if imports:
                        return run_named_modules(repo, named, mode, imports=imports)
                    return run_named_modules(repo, named, mode)
                finally:
                    GATE_CHOSE_NATEDEV.reset(token)
            # A gate assigned to natedev checks its checkout at the end, like every other gate.
            return run_routed(lambda _routed, _dirty: run_local_subset((), type_dirs) if types_only
                              else run_local(type_dirs))
        case MacLinuxAssignment(assignment=guest_assignment):
            key = f"enabled.{guest_assignment.destination.target}"
            try:
                enabled = conf.read("build_targets").value(key, conf.on_off, default=False, recover_invalid=False)
            except conf.Unusable as error:
                raise MacLinuxGateRefused(f"Mac Linux guest gate cannot read build_targets.conf {key}: {error}") from error
            if not enabled:
                raise MacLinuxGateRefused(f"Mac Linux guest gate refused with build_targets.conf {key}=off")
            run_selected = partial(run_guest, guest_assignment)
        case AwsGateAssignment(assignment=aws_assignment):
            run_selected = partial(run_cloud, aws_assignment)
        case _:
            raise GateRefused(f"The gate does not support the assigned target {target}")

    def select_and_run(routed: RoutedGateTree, dirty: set[str]) -> GateRun:
        if types_only:
            return run_selected(TreeSelection((), routed.tree), NoGateRecord())
        if named or imports:
            selection = TreeSelection(tuple(f"scripts/{name}" for name in named), routed.tree, imports)
            # A named run writes no gate_run on any machine, as run_suites does for NamedModules.
            run = run_selected(selection, NoGateRecord())
            return replace(run, selection_certified=False, coverage=ModuleCoverage.SUBSET)
        if mode is SuiteMode.GATE:
            return run_selected(ALL_MODULES, RecordSelection("full"))

        selected: AllModules | TreeSelection = ALL_MODULES
        record = RecordSelection("full")
        if not full:
            tested_tree = (UnrecordableTestTree("checkout is dirty", tuple(sorted(dirty))) if dirty
                           else head_test_tree(repo))
            if isinstance(tested_tree, CleanTestTree) and tested_tree.tree != routed.tree:
                raise GateRefused("The checkout changed before test selection")
            modules = discover_test_modules(repo)
            saved = placement_selection_file(repo)
            retry = saved is not None and saved.exists()
            selection, ledger = select_targeted_modules(repo, tested_tree, modules, source=source)
            if not retry and ledger.reuse(report=not type_dirs):
                if type_dirs and isinstance(target, MacLinuxAssignment):
                    return run_selected(TreeSelection((), routed.tree), NoGateRecord())
                return finish_remote(GateRun((), 0.0, 0.0, tests_reused=True))
            paths = selection.modules if isinstance(selection, AffectedSelection) else tuple(path for _, path in modules)
            selected = TreeSelection(tuple(str(path.relative_to(repo)) for path in paths), routed.tree)
            if isinstance(selection, AffectedSelection):
                record = RecordSelection("affected")
            if isinstance(selection, AffectedSelection) and not selection.modules:
                if type_dirs:
                    if isinstance(target, MacLinuxAssignment):
                        return run_selected(selected, NoGateRecord())
                    return finish_remote(GateRun((), 0.0, 0.0, selection_certified=True))
                routed.pending_pass = PendingEmptyAffectedPass(ledger, selection, modules, NO_FULL_RUN_REQUIRED,
                                                              started_at=time.time())
                return GateRun((), 0.0, 0.0, selection_certified=True)

        return run_selected(selected, record)

    return run_routed(select_and_run)


def gate_output_path() -> str:
    """Name the file that holds this gate's output, or the output itself."""
    try:
        path = os.readlink("/proc/self/fd/1")
    except OSError:
        return "the gate output"
    return path if path.startswith("/") and Path(path).is_file() else "the gate output"


def time_limit_notice(run: GateRun, output: str) -> str:
    """Give the owner the limit, a count and the first names of each group, and where the full report is."""
    header = run.time_limit_report.split("\n", 1)[0].split("; running modules:", 1)[0]
    groups = (("Stopped at the limit", [job for job in run.jobs if job.killed_for and job.seconds]),
              ("Did not start", [job for job in run.jobs if job.killed_for and not job.seconds]),
              ("Failed", [job for job in run.jobs if job.returncode and not job.killed_for]))
    # The notice names this many modules in each group; the gate output keeps the full report.
    shown = conf.read("gate").whole("time_limit_notice.names")
    lines = [header]
    for label, jobs in groups:
        if not jobs:
            continue
        names = ", ".join(f"{job.suite}/{job.module}" for job in jobs[:shown])
        more = len(jobs) - shown
        lines.append(f"{label}: {len(jobs)} modules: {names}" + (f" and {more} more" if more > 0 else ""))
    lines.append(f"Full report: {output}")
    return "\n".join(lines)


def tell_time_limit(owner: str, repo: Path, run: GateRun) -> None:
    """Report a stopped run to its owner."""
    from scripts.message import send_budget, session_send

    if not switch.allowed(GATE_TIME_ALERT):
        return
    try:
        # Use stdin because a long report can exceed the argument size limit.
        sent = subprocess.run(session_send.send_argv("--to", owner, "--from", "gate",
                              "--key", f"gate-time-limit:{repo}", urgent=False),
                              input=time_limit_notice(run, gate_output_path()), capture_output=True, text=True,
                              check=False, env=notice_environment(), timeout=send_budget.seconds())
        if sent.returncode:
            raise ValueError(failure_detail(sent))
        print(f"Gate time limit notice: {sent.stdout.strip()}", flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Gate time limit notice could not be sent: {error}", flush=True)


# Set while a gate runs named modules on natedev by its own choice: a nested parent, a prepared copy or no targets.
GATE_CHOSE_NATEDEV: ContextVar[bool] = ContextVar("gate_chose_natedev", default=False)
# A merge search run ends at its first module that fails twice (List 2714). The AWS request carries it to the box.
GATE_FAIL_FAST: ContextVar[bool] = ContextVar("gate_fail_fast", default=False)


def run_named_modules(repo: Path, names: Sequence[str], mode: SuiteMode, *,
                      local_grant: LocalGateAssignment | NoLocalGateGrant = NO_LOCAL_GATE_GRANT,
                      imports: tuple[str, ...] = ()) -> GateRun:
    """Run the named modules through shared admission, with the hold exemption for the configured unit.

    The unit identity is not proof against a session that claims to be that unit.
    It is the same trust that the run limit exemption uses.
    """
    from scripts.lint import memory_admit
    if (isinstance(local_grant, NoLocalGateGrant) and not GATE_CHOSE_NATEDEV.get()
            and "BUILDLOG_PLACEMENT_FILE" not in os.environ
            and not isinstance(outer_reservation(match_cpu_pool=True), OuterReservation)):
        return run_named_modules_in_queue_place(repo, names, mode)
    try:
        exempt_unit = admission_records.read_memory_config().policy.repository_runs.exempt_unit
    except conf.Unusable as error:
        raise GateRefused(str(error)) from error
    machine: SharedMachine | HoldExemptNamedModuleMachine = SHARED_MACHINE
    if exempt_unit:
        caller = step_identity(mode.value, str(repo))
        labels: Mapping[str, memory_admit.UnitMembership] = {}
        if caller.session_id and not caller.unit:
            labels = memory_admit.priority_labels([caller.session_id])
        if memory_admit.queue_unit(caller.unit, caller.session_id, labels) == exempt_unit:
            machine = HoldExemptNamedModuleMachine()
    selected = NamedModules(tuple(f"scripts/{name}" for name in names))
    if imports:
        return run_suites(repo, mode=mode, machine=machine, local_grant=local_grant, selected=selected, imports=imports)
    return run_suites(repo, mode=mode, machine=machine, local_grant=local_grant, selected=selected,
                      time_limit=gate_record.NoGateTimeLimit("named modules"))


def named_modules_gate_step(repo: Path, names: Sequence[str], mode: SuiteMode) -> list[str]:
    """Name the gate-step command that asks the queue for a place for the named modules (List 2754)."""
    selection = "--affected" if mode is SuiteMode.TARGETED else "--tests-only"
    modules = [word for name in names for word in ("--module", name)]
    return [str(repo / "scripts/lib/py"), str(repo / "scripts/copies/copies.py"), "gate-step", "--repo", str(repo), "--",
            "./scripts/lib/py", "scripts/production/gate.py", selection, "--repo", "{tree}", *modules]


def run_named_modules_in_queue_place(repo: Path, names: Sequence[str], mode: SuiteMode) -> GateRun:
    """Run named modules with no queue place where the queue puts them, through the one start path (List 2602)."""
    started = time.monotonic()
    returncode = subprocess.run(named_modules_gate_step(repo, names, mode), cwd=repo, check=False).returncode
    job = GateJobResult("queue place", ", ".join(names), returncode, time.monotonic() - started,
                        "" if returncode == 0 else f"copies.py gate-step exit={returncode}")
    return GateRun((job,), job.seconds, 0.0, coverage=ModuleCoverage.SUBSET)


def _caller_address(session_id: str) -> str:
    """Address the caller's conversation: a Codex thread is a codex: address, and send.py reads session: as Claude."""
    return f"codex:{session_id}" if session_id == os.environ.get("CODEX_THREAD_ID") else f"session:{session_id}"


def run_tests_only(args: GateArguments, mode: SuiteMode, target: GateTarget) -> int:
    from scripts.copies import copies
    try:
        repo = Path(args.repo).expanduser().resolve()
        with gate_cleanup_scope(scratch.copy_lock(repo)) as cleanup:
            caller = admission_records.request_owner("")
            if isinstance(caller, admission_records.QueueCaller):
                owner = (_caller_address(caller.session_id) if caller.session_id else caller.name) or copies.source_owner(repo)
            else:
                owner = copies.source_owner(repo)
            _ = cleanup.enter_context(gate_recovery(repo))
            _ = cleanup.enter_context(admission_records.default_owner(
                owner if isinstance(caller, admission_records.OwnerNotGiven) else ""))
            fail_fast = GATE_FAIL_FAST.set(args.fail_fast)
            try:
                result = run_gate_suites(repo, module_time_limit_s=args.module_time_limit_s, full=args.full,
                                         mode=mode, gate_job=args.gate_job, target=target, named=args.modules,
                                         daily_limit=daily_limit_scope(args.daily_limit_words), imports=args.imports)
            finally:
                GATE_FAIL_FAST.reset(fail_fast)
            if result.time_limit_report:
                tell_time_limit(owner, repo, result)
            record_main_red(repo, result)
            return 0 if result.passed else 1
    except GatePlacementIncomplete:
        raise
    except (admission_records.CopyError, GateRefused, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print(f"REFUSED: {error}", file=sys.stderr, flush=True)
        return 1


def _sweep_nightly_build_folders() -> None:
    """Sweep unused build folders after the nightly run."""
    from scripts.lint import sweep

    _ = sweep.sweep_unused_folders_all_machines()


class NightlyArguments(argparse.Namespace):
    unit: str = ""
    result: str = ""


def parse_nightly_arguments(arguments: Sequence[str], parser: argparse.ArgumentParser) -> NightlyArguments:
    if arguments[0] == "nightly-assigned":
        _ = parser.add_argument("--unit", required=True)
        _ = parser.add_argument("--result", default="")
    return parser.parse_args(arguments[1:], namespace=NightlyArguments())


def parse_gate_arguments(arguments: Sequence[str], parser: argparse.ArgumentParser, *,
                         repo_default: str) -> GateArguments:
    from scripts.build_queue import first_step
    parser.description = __doc__
    add_suite_arguments(parser, repo_default=repo_default)
    for name in ("merge-branch", "unit-branch", "checkpoint", "previous-checkpoint", "unit", "phase"):
        _ = parser.add_argument(f"--{name}", default="")
    _ = parser.add_argument("--body", default=GateArguments.body)
    _ = parser.add_argument("--change-review", default="", help="the change-review list to add rows to")
    _ = parser.add_argument("--production", default="",
                            help="the production staff name (default: the calling showrunner's)")
    _ = parser.add_argument("--promote", action="store_true")
    _ = parser.add_argument("--main-repo", "--main-checkout", default=GateArguments.main_repo)
    _ = parser.add_argument("--tests-only", action="store_true")
    _ = parser.add_argument("--fail-fast", action="store_true",
                            help="end the run at the first module that fails again alone (merge search runs)")
    _ = parser.add_argument("--affected", action="store_true", help="run affected tests in a temporary test folder")
    _ = parser.add_argument("--nightly", action="store_true", help="fetch and fully test origin/<merge-branch> in a shared clone")
    _ = parser.add_argument("--nightly-copy-commit", help=argparse.SUPPRESS)
    _ = parser.add_argument("--types-only", action="store_true",
                            help="type check this checkout without running test modules")
    _ = parser.add_argument("--nightly-report", action="store_true",
                            help="report the scheduled type check to the production owner")
    _ = parser.add_argument("--promote-only", action="store_true",
                            help="promote origin/<merge-branch> to main with a collected CI verdict")
    _ = parser.add_argument(OUTSIDE_DAILY_LIMIT_FLAG, dest="daily_limit_words", default="",
                            help="nate's words that put this run outside daily_limit_usd; monthly_limit_usd still counts it")
    args = parser.parse_args(arguments, namespace=GateArguments(repo=repo_default))
    if args.affected and (args.tests_only or args.nightly or args.promote_only or args.promote):
        parser.error("--affected cannot be combined with --tests-only, --nightly or promotion")
    if args.promote_only and not args.merge_branch:
        parser.error("--promote-only needs --merge-branch")
    if args.nightly_copy_commit is not None and not args.nightly:
        parser.error("--nightly-copy-commit needs --nightly")
    if args.nightly and not args.merge_branch:
        parser.error("--nightly needs --merge-branch")
    if args.nightly and not (args.unit or args.production):
        parser.error("--nightly needs --unit or --production")
    if args.nightly and (args.tests_only or args.promote_only or args.promote):
        parser.error("--nightly cannot be combined with --tests-only or promotion")
    if args.types_only and (args.nightly or args.tests_only or args.affected or args.promote_only
                            or args.promote or args.modules):
        parser.error("--types-only cannot be combined with tests, --nightly or promotion")
    if args.nightly_report and not (args.types_only and args.merge_branch):
        parser.error("--nightly-report needs --types-only and --merge-branch")
    if error := first_step.gate_module_mode_error(
            has_modules=bool(args.modules), tests_only=args.tests_only, affected=args.affected):
        parser.error(error)
    if not (args.tests_only or args.affected or args.promote_only or args.nightly or args.types_only):
        required = ("merge_branch", "unit_branch", "checkpoint", "previous_checkpoint", "unit", "phase")
        missing = [name.replace("_", "-") for name in required if not getattr(args, name)]
        if missing:
            parser.error(f"required: {', '.join('--' + name for name in missing)}")
    for name in args.modules:
        if name.startswith("scripts/"):
            parser.error(f"--module {name!r} needs a path under scripts/, for example lib/test_x.py")
    return args


def check_named_modules(repo: Path, names: Sequence[str]) -> None:
    scripts = repo / "scripts"
    for name in names:
        relative = Path(name)
        path = scripts / relative
        if (len(relative.parts) < 2 or relative.is_absolute() or relative.as_posix() != name
                or ".." in relative.parts or "__pycache__" in relative.parts[:-1]
                or not is_test_module(name)
                or any((scripts / parent).is_symlink() for parent in relative.parents if parent != Path("."))
                or not path.is_file()):
            raise GateRefused(f"--module {name!r} does not name a test module in {repo}. "
                              + "Use a path under scripts/, for example lib/test_x.py.")


def check_prepared_gate_source(arguments: Sequence[str], parser: argparse.ArgumentParser, source: Path) -> None:
    """Check the gate arguments and named modules in the prepared source."""
    if arguments and arguments[0] in {"nightly-assigned", "nightly-check"}:
        _ = parse_nightly_arguments(arguments, parser)
        return
    args = parse_gate_arguments(arguments, parser, repo_default=".")
    if args.nightly and args.unit:
        try:
            _ = _nightly_unit(args)
        except admission_records.CopyError as error:
            print(f"REFUSED: {error}", file=sys.stderr, flush=True)
            raise SystemExit(1) from None
    if not args.modules:
        return
    repo = (source / Path(args.repo).expanduser()).resolve()
    if not repo.is_relative_to(source):
        parser.error("The gate --repo must stay in the prepared source. Use --repo '{tree}'.")
    try:
        check_named_modules(repo, args.modules)
    except GateRefused as error:
        parser.error(str(error))


def submit_committed_gate(repo: Path, arguments: Sequence[str], modules: Sequence[str]) -> int:
    """Submit the current commit through the same handoff as copies run."""
    from scripts.build_queue import first_step
    from scripts.copies import copies

    if checked_git(repo, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        raise GateRefused("Commit your changes first. The build queue runs a commit.")
    check_named_modules(repo, modules)
    commit = checked_git(repo, "rev-parse", "--verify", "HEAD")
    command = ["./scripts/lib/py", copies.GATE_SCRIPT]
    remaining = iter(arguments)
    for word in remaining:
        if word in ("--repo", "--checkout"):
            _ = next(remaining)
        elif not word.startswith(("--repo=", "--checkout=")):
            command.append(word)
    command.extend(("--repo", "{tree}"))
    try:
        owner = copies.caller_owner()
    except copies.CopyError:
        owner = copies.source_owner(repo)
    with admission_records.default_owner(owner):
        try:
            return copies.run_copy(copies.CopyArguments(repo=str(repo), owner=owner), command,
                                   copies.CommittedSource(commit), copies.NO_MERGE)
        except copies.RunTerminated:
            print("REFUSED: TERM stopped the queued gate.", file=sys.stderr, flush=True)
            return copies.TERMINATED_EXIT
        except (copies.CopyError, first_step.FirstStepRefused) as error:
            print(f"REFUSED: {error}", file=sys.stderr, flush=True)
            return error.exit_code


def is_gate_guest() -> bool:
    """Identify an EC2 instance or the Mac Linux guest."""
    if sys.platform != "linux":
        return False
    # The Mac Linux guest mounts the Mac's SSH public keys here.
    if Path("/var/guest-keys").is_mount():
        return True
    try:
        return Path("/sys/class/dmi/id/sys_vendor").read_text(encoding="utf-8").strip() == "Amazon EC2"
    except (OSError, UnicodeError):
        return False


def main(argv: Sequence[str] | None = None) -> int:
    prepared = os.environ.get("BUILDLOG_PREPARED_COPY")
    handed_off = caller_env.take_prepared_gate_handoff()
    import_request = os.environ.get(FAST_TRACK_IMPORTS)
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"nightly-assigned", "nightly-check"}:
        nightly_parser = argparse.ArgumentParser(prog=f"gate.py {arguments[0]}", allow_abbrev=False)
        options = parse_nightly_arguments(arguments, nightly_parser)
        try:
            return assign_nightly_red(options.unit, options.result) if arguments[0] == "nightly-assigned" else check_nightly_assignments()
        except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"REFUSED: {error}", file=sys.stderr, flush=True)
            return 1
    parser = argparse.ArgumentParser(allow_abbrev=False)
    args = parse_gate_arguments(arguments, parser, repo_default=str(Path.cwd()))
    # Only the controller can read the nightly service cgroup.
    if args.types_only and not is_gate_guest():
        from scripts.production import nightly_run

        try:
            pid = int(os.environ.get("COPIES_RUN_PID", ""))
        except ValueError:
            pid = 0
        if pid <= 0 or not isinstance(process_start(pid), Started) or not nightly_run.started_by_nightly(pid):
            parser.error(nightly_run.TYPE_CHECK_REFUSAL)
    args.command = ("gate.py", *arguments)
    args.gate_job = gate_job_for_command(args.command)
    source = (Path(__file__).resolve().parents[2] if args.nightly_copy_commit is not None
              else Path(args.repo).expanduser().resolve())
    copy_checkout = Path(prepared) if prepared else None
    if (handed_off and (args.affected or args.types_only) and copy_checkout is not None
            and source != copy_checkout and source.is_relative_to(copy_checkout)
            and git_files.locate(source).toplevel == copy_checkout):
        source = copy_checkout
        args.repo = str(source)
    args.prepared_copy = handed_off and source == copy_checkout
    try:
        test_mode = args.affected or args.tests_only or args.types_only
        if test_mode and handed_off and not args.prepared_copy:
            raise GateRefused("Use the prepared checkout as the gate repository.")
        if import_request is not None:
            if not args.prepared_copy or not args.tests_only or args.affected or args.full:
                raise GateRefused("Import checks require a prepared test copy")
            try:
                args.imports = read_import_paths(cast(object, json.loads(import_request)))
            except ValueError as error:
                raise GateRefused(str(error)) from error
        with ExitStack() as scope:
            from scripts.build_queue import first_step
            target: GateTarget = NO_GATE_ASSIGNMENT
            needs_placement = test_mode and "BUILDLOG_PLACEMENT_FILE" not in os.environ
            if needs_placement and os.environ.get(admission_client.RESERVED_STEP_ENV):
                parent = outer_reservation(match_cpu_pool=True)
                if not isinstance(parent, OuterReservation):
                    raise GateAssignmentRefused("The parent gate reservation is stale or unavailable")
                _ = scope.enter_context(first_step.report_parent_gate_targets(parent))
                target = ParentGateAssignment()
            elif needs_placement and not args.prepared_copy:
                if guest_parent := os.environ.get(GUEST_GATE_PARENT_PID):
                    from scripts.lib.python_startup import runtime_test_proof

                    if not is_gate_guest() or not runtime_test_proof.has_gate_ancestor(guest_parent):
                        raise GateAssignmentRefused("The guest gate parent is stale or unavailable")
                    target = ParentGateAssignment()
                elif "GATE_PARENT_PID" in os.environ:
                    raise GateAssignmentRefused("The gate parent has no queue reservation")
                else:
                    return submit_committed_gate(git_files.locate(source).toplevel, arguments, args.modules)
            elif not args.nightly and not args.types_only:
                target = checked_gate_target(args)
                if test_mode and isinstance(target, NoGateAssignment) and not args.prepared_copy:
                    raise GateAssignmentRefused("The gate has no queue placement")
            if args.types_only:
                check_target: Callable[[], GateTarget] = (
                    partial(checked_gate_target, args) if isinstance(target, NoGateAssignment) else lambda: target)
                with unwind_gate_on_sigterm():
                    return type_check(args, source, check_target)
            if args.promote_only and isinstance(target, NoGateAssignment):
                target = first_step.local_gate_name()
            checkpoint = not (args.affected or args.tests_only or args.nightly or args.promote_only)
            with unwind_gate_on_sigterm(settle_sigint=args.nightly) if not checkpoint else nullcontext():
                return run_gate_command(args, target)
    except GatePlacementIncomplete as error:
        print(error, file=sys.stderr, flush=True)
        return error.status
    except (GateRefused, git_files.GitFilesError, FirstStepRefused, CopyError,
            OSError, conf.Unusable, subprocess.SubprocessError) as error:
        print(f"REFUSED: {error}", file=sys.stderr, flush=True)
        return 1


_gate_stop_records: ContextVar[ExitStack | Literal["write now"]] = ContextVar("gate_stop_records", default="write now")


def _record_gate_time_stop(factor: float, work: str) -> None:
    from scripts.lib import limit_stops

    limit = limit_stops.ConfigLimit("gate", "gate_time_limit_factor")
    records = _gate_stop_records.get()
    if isinstance(records, ExitStack):
        _ = records.callback(limit_stops.record, limit, factor, work)
    else:
        limit_stops.record(limit, factor, work)


@contextmanager
def _affected_gate_folder(parent: PreparedTestRunsParent) -> Generator[Path]:
    caller_state = os.environ.get("XDG_STATE_HOME")
    with ExitStack() as records, test_run_folder(parent) as folder:
        if caller_state is None:
            _ = os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = caller_state
        # Write after the test folder restores the caller's run marker.
        token = _gate_stop_records.set(records)
        try:
            yield folder
        finally:
            _gate_stop_records.reset(token)


def run_gate_command(args: GateArguments, target: GateTarget) -> int:
    if args.affected or args.tests_only:
        source = Path(args.repo).expanduser().resolve()
        check_named_modules(source, args.modules)
        mode = SuiteMode.TARGETED if args.affected else SuiteMode.GATE
        outer_run = _affected_gate_folder(gate_suite_parent(source, CHECKOUT_TEST_RUNS)) if args.affected else nullcontext()
        notices: list[str] = []
        token = _NO_TESTS_NOTICE.set(notices)
        try:
            with gate_cleanup_scope(outer_run) as cleanup:
                assigned = cleanup.enter_context(gate_suite_target(args, source, target))
                status = run_on_gate_target(assigned, lambda current: run_tests_only(args, mode, current))
        finally:
            _NO_TESTS_NOTICE.reset(token)
        if status == 0 and notices:
            print(f"{run_result.NO_TESTS_PREFIX} {notices[-1]}", flush=True)
        return status
    try:
        if args.nightly:
            if args.nightly_copy_commit is None:
                return launch_nightly(args)
            return nightly(args, Path(__file__).resolve().parents[2])
        document = gate_production(args)
        checkout = Path(args.main_repo if args.promote_only and not args.enrolled else args.repo).expanduser().resolve()
        if not args.promote_only:
            with gate_cleanup_scope(scratch.copy_lock(checkout), gate_recovery(checkout)):
                return merge_checkpoint(args, target)
        with scratch.copy_lock(checkout):
            promote(args)
            production, review_list = change_review_list(args, document)
            if review_list is not None:
                record_changes(checkout, review_list, production, args.merge_branch)
            return 0
    except GatePlacementIncomplete:
        raise
    except (admission_records.CopyError, GateRefused, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        if args.nightly and isinstance(error, KeyboardInterrupt):
            return 128 + signal.SIGINT
        print(f"REFUSED: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
