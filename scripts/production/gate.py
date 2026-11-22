#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Merge a checkpoint, run the complete gate, then push (and optionally promote).

The queue reservation and the test runner governor use separate configuration keys.
The governor starts a job when its expected memory fits and a CPU slot is free.
With no job running, the governor always starts one job.
Memory samples update the queue reservation and the recorded peaks.
A module above the governor's memory limit stops and runs again alone.
gate.conf sets the memory retry count. Each stop sends a message to sdlc.
A job still running at the module time limit fails the gate (default 1800 s).
After the parallel pass, up to eight failed test modules run once more, alone.
Time-limited jobs and the type check do not run again. Each test module uses a
builds.slice scope when its probe succeeds, unless disabled or already in that slice.
--tests-only runs the same suite runner without changing git refs or files.
Clean trees reuse full passes on the same host. Merge gates run all modules.
Targeted tests select affected modules from a certified ancestor. --nightly validates a shared clone.
SharedMachine is the default. WholeMachine uses one job per CPU without shared admission or failure reruns.
Merge and tests-only runs omit type checks.
The daily --nightly run checks all scripts, including hooks.
A nightly type failure reports the checker output without requiring full test runs.
A green nightly sends a result push unless gate.conf disables it.
A red nightly records its result and notifies sdlc.
The nightly run sends type diagnostics to the units that changed the code.
The user receives a push after the nightly run or after sdlc assigns the fix.
A failure before the checks start sends the reason. Silence keeps the newest result.
A unit checkpoint commit without its Change-Review line is refused before the merge. After the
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
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
import fcntl
import hashlib
import inspect
from importlib import import_module
import json
import math
import os
from pathlib import Path
import platform
import re
from secrets import token_hex
import select
import shlex
import shutil
import signal
import stat
import statistics
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Literal, Never, TextIO, cast

from scripts.agents import remote
from scripts.lib import process_group
from scripts.lib.process_start import Gone, Started, Unreadable, Zombie, process_start, process_start_before
from scripts.copies import copies
from scripts.lib import build_folders, cancellation, conf, land_main, main_push_lock, session_folder, unit_runs, waiting_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import gate_job_for_command, read_step_names
from scripts.lint import sweep
from scripts.message import send_budget, session_send
from scripts.production import (  # noqa: E402
    affected_modules, change_review, land_runs, session_staff, showrunners, staff, unit_config, unit_lookup, unit_names,
)
from scripts.production.gate_modules import GateRefused, discover_test_modules, test_module_name
from scripts.production.gate_routes import (
    ALL_MODULES as ALL_MODULES, AllModules as AllModules, CloudGateRoute,
    GateJobKind as GateJobKind, GateJobResult as GateJobResult, GateRun as GateRun,
    MacGateCancellation as MacGateCancellation, MacGateExcludeFileMissing as MacGateExcludeFileMissing,
    MacGateExclusions as MacGateExclusions, ModuleCoverage, SelectedModules as SelectedModules,
    SuiteMode as SuiteMode, TreeSelection as TreeSelection,
)
from scripts.production import mac_gate_process
from scripts.production.affected_modules import (  # noqa: E402
    AffectedSelection, CertifiedBase, FullSuite, NoCertifiedBase, select_affected,
)
from scripts.direct.local_release_wait import local_release_waiter  # noqa: E402
from scripts.build_hold import build_hold  # noqa: E402
from scripts.buildlog import store  # noqa: E402
from scripts.buildlog.store import host_name  # noqa: E402
from scripts.lib.testing_folders import test_run_folder
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.lib.process_failure import failure_detail  # noqa: E402
from scripts.lib import scratch  # noqa: E402
from scripts.test_times import gate_record
from scripts.build_queue import admission_records  # noqa: E402
from scripts.build_queue import progress_profile
from scripts.build_queue.admission_client import AdmissionHoldCheck  # noqa: E402
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.build_queue.queue_place import (  # noqa: E402
    QueuePlace, QueuePlaceRefused, UnreservedProgram, queue_place, suite_scope_prefix,
)

DEFAULT_MAX_RUNNING_JOBS = max(1, (os.cpu_count() or 2) // 2)
TEST_HERDR_BIN = "/nonexistent/herdr"
# The largest measured module was 0.52 GiB; this includes the 1.2 growth margin.
UNRECORDED_MODULE_RESERVATION_MIB = 640
# A module still running this long is killed and the run is red: a hung module holds every gate
# behind it. The slowest measured module took 387 s at load 152 (direct/test_verify_mac_offload.py,
# 2026-10-18); the limit is about 4.6 times that.
DEFAULT_MODULE_TIME_LIMIT_S = 1800
RERUN_LIMIT = 8
RELEASE_LOCK_WAIT_S = 60
# basedpyright resolves bpy with these Blender stubs.
# Later versions report diagnostics in bake_textures.py.
TYPECHECK_REQUIREMENTS = ("fake-bpy-module==20260822",)
NIGHTLY_TYPE_DIRS = ("scripts",)
NIGHTLY_TYPE_DIAGNOSTIC_LINES = 20
NIGHTLY_TYPE_LINE_BYTES = 512
# An unrecorded type job keeps its own fallback; recorded jobs all use one margin.
TYPES_MEMORY_MIB = 3072
MEMORY_PEAK_MARGIN = 1.2
# Report a module when its runtime exceeds this factor and the floor above its recent median.
# On 2026-10-19, one module increased from 49 s to 1264 s without a report.
# Four tests each reached a 300 s timeout. System load alone changed runtime by about 2x.
# The median reports a repeated regression for about three runs before it becomes the baseline.
SLOW_MODULE_FACTOR = 3.0
SLOW_MODULE_FLOOR_S = 60.0
MODULE_HISTORY_RUNS = 5
MEMORY_SAMPLE_SECONDS = 0.25
EXEC_GATE_COMMAND = """import os, signal, sys
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
os.execvp(sys.argv[1], sys.argv[1:])
"""
# Protect the module until its runner can watch the gate and reap its descendants.
SUITE_BOOTSTRAP = """import ctypes, os, signal, sys
if sys.platform == "linux":
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot set the gate parent death signal")
    if os.getppid() != int(os.environ["GATE_PARENT_PID"]):
        os.kill(os.getpid(), signal.SIGKILL)
""" + EXEC_GATE_COMMAND
WAIT_FOR_GATE_OWNER = 'read -r start || exit 125; '
RUN_GATE_JOB = 'exec 0</dev/null; exec "$@"'
# Stop the job group when the gate closes the owner pipe.
WATCH_GATE_OWNER = '(read -r end || kill -KILL "-$$") <&0 & '


@dataclass
class GateFailureBoundary:
    """Keep the cleanup failure and the caller's mask through gate exits."""
    incoming_mask: frozenset[int] | None = None
    cleanup_failure: BaseException | None = None

    def begin_cleanup(self) -> None:
        if self.incoming_mask is None:
            self.incoming_mask = frozenset(signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}))


ACTIVE_GATE_FAILURE: ContextVar[GateFailureBoundary | None] = ContextVar("merge_gate_failure", default=None)


@contextmanager
def gate_failure_boundary(*, terminal: bool = False) -> Generator[GateFailureBoundary]:
    current = ACTIVE_GATE_FAILURE.get()
    if current is not None:
        yield current
        return
    boundary = GateFailureBoundary()
    token = ACTIVE_GATE_FAILURE.set(boundary)
    try:
        yield boundary
    except BaseException as error:
        if terminal and isinstance(error, SystemExit):
            raise
        if boundary.cleanup_failure is not None and error is not boundary.cleanup_failure:
            raise boundary.cleanup_failure from error
        raise
    finally:
        ACTIVE_GATE_FAILURE.reset(token)
        if boundary.incoming_mask is not None and not terminal:
            # A pending SIGINT must not replace the failure that started cleanup.
            with suppress(KeyboardInterrupt):
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, boundary.incoming_mask)


@dataclass
class GateArguments(argparse.Namespace):
    """Typed command-line boundary; merge fields are validated before use."""
    repo: str = ""
    merge_branch: str = ""
    unit_branch: str = ""
    checkpoint: str = ""
    previous_checkpoint: str = ""
    change_review: str = ""
    production: str = ""
    unit: str = ""
    phase: str = ""
    body: str = ""
    promote: bool = False
    main_repo: str = ""
    ssh: str = ""
    mac_host: str = ""
    mac_repo: str = ""
    module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S
    affected: bool = False
    tests_only: bool = False
    promote_only: bool = False
    full: bool = False
    nightly: bool = False
    modules: list[str] = field(default_factory=list)
    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED


class NightlyRunState(Enum):
    NOT_STARTED = auto()


@dataclass(frozen=True)
class SharedMachine:
    """Share the machine through admission, holds, memory limits, and CPU slots."""


@dataclass(frozen=True)
class WholeMachine:
    """Use every CPU without shared admission, holds, or failure reruns."""
    module_seconds: dict[str, float] = field(default_factory=dict[str, float])


SHARED_MACHINE = SharedMachine()


@dataclass(frozen=True)
class GateJobRequest:
    """A job to start, with its original path retained for holds and retries."""
    suite: str
    path: Path
    module: str
    kind: GateJobKind = GateJobKind.TEST_MODULE


class LaunchStage(Enum):
    WAITING = auto()
    RELEASED = auto()
    TERM_SENT = auto()
    KILL_SENT = auto()
    REAPED = auto()


@dataclass(frozen=True)
class AwaitingGateChild:
    """The launch has no child process yet."""


@dataclass(frozen=True)
class GateStopDeadline:
    term: float
    final: float

    @classmethod
    def start(cls) -> GateStopDeadline:
        now = time.monotonic()
        grace = admission_records.read_memory_config().program_stop_seconds
        return cls(now + grace / 2, now + grace)


@dataclass(eq=False)
class GateLaunch:
    """Own one job from allocation until its group stops."""
    slot: SharedCPUSlot | NoSharedCPU = field(default_factory=lambda: NoSharedCPU())
    resources: ExitStack = field(default_factory=ExitStack)
    owner_pipe: ExitStack = field(default_factory=ExitStack)
    child: subprocess.Popen[str] | AwaitingGateChild = field(default_factory=AwaitingGateChild)
    stage: LaunchStage = LaunchStage.WAITING
    stop_deadline: GateStopDeadline | None = None
    job: RunningGateJob | None = None

    def attach_job(self, job: RunningGateJob) -> None:
        self.job = job
        self.child = job.process
        job.launch = self

    def release_resources(self) -> None:
        assert self.stage is LaunchStage.REAPED
        if isinstance(self.slot, SharedCPUSlot):
            self.slot.release()
        self.resources.close()


ACTIVE_GATE_LAUNCH: ContextVar[GateLaunch | None] = ContextVar("merge_gate_launch", default=None)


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
    peak_memory_mib: float = 0.0
    kind: GateJobKind = GateJobKind.TEST_MODULE
    cpu_seconds: float = 0.0
    memory_stopped: bool = False
    launch: GateLaunch | None = None


@dataclass(frozen=True)
class RecordedJobPeaks:
    """Peaks from before this run, used to size every job's reservation."""
    modules_mib: dict[str, float]
    types_mib: dict[str, float]
    types_key: str

    def reservation_mib(self, job: GateJobRequest) -> float:
        if job.kind is GateJobKind.TYPE_CHECK:
            peaks, key, fallback_mib = self.types_mib, self.types_key, float(TYPES_MEMORY_MIB)
        else:
            peaks, key = self.modules_mib, f"{job.suite}/{job.module}"
            fallback_mib = max(peaks.values()) * MEMORY_PEAK_MARGIN if peaks else float(UNRECORDED_MODULE_RESERVATION_MIB)
        return peaks[key] * MEMORY_PEAK_MARGIN if key in peaks else fallback_mib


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
    owned_by_launch: bool = False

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
                    reader, writer = os.pipe()
                    _ = cleanup.callback(os.close, reader)
                    _ = cleanup.callback(os.close, writer)
                    os.set_blocking(reader, False)
                    os.set_blocking(writer, False)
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
    path = Path(os.environ.get("BUILDLOG_JOBSERVER_FIFO", "/dev/steve"))
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        yield NoSharedCPU()
        return
    except OSError as error:
        raise GateRefused(f"shared CPU pool {path}: {error}") from error
    with ExitStack() as descriptors:
        _ = descriptors.callback(os.close, descriptor)
        mode = os.fstat(descriptor).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISCHR(mode)):
            raise GateRefused(f"shared CPU pool is not a FIFO or character device: {path}")
        blocking = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        _ = descriptors.callback(os.close, blocking)
        pool = SharedCPUPool(descriptor, blocking)
        try:
            yield pool
        finally:
            if not sys.is_finalizing():
                with cancellation.defer_cleanup_signals():
                    for slot in pool.owned:
                        if not slot.owned_by_launch:
                            slot.release()


def merge_gate_governor_gib() -> float:
    """Read one memory setting when the gate uses it."""
    try:
        value = conf.read("build_admission").number("merge_gate_governor_gib")
    except conf.Unusable as error:
        raise GateRefused(str(error)) from error
    return value


def tell_memory_stop(repo: Path, job: RunningGateJob, limit_gib: float,
                     mode: SuiteMode, rerun: bool) -> None:
    """Report each memory stop without changing the gate result on delivery failure."""
    from scripts.message import send_budget, session_send

    try:
        branch = checked_git(repo, "branch", "--show-current")
        checkpoint = checked_git(repo, "rev-parse", "--short", "HEAD")
        action = "runs again alone" if rerun else "the gate fails"
        text = (f"{mode.value} gate {branch} checkpoint {checkpoint}.\n"
                f"{job.suite}/{job.module} stopped at {job.peak_memory_mib / 1024:.3f} GiB; "
                f"limit {limit_gib:g} GiB; {action}.")
        sent = subprocess.run(session_send.send_argv("--to", "sdlc", "--from", "gate", "--text", text),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              check=False, timeout=send_budget.seconds())
        if sent.returncode:
            raise ValueError(failure_detail(sent))
    except Exception as error:
        print("Memory stop message could not be sent: " + " ".join(str(error).split()), flush=True)


@contextmanager
def gate_reservation(repo: Path, temporary: Path, hold: BuildHoldWait, *,
                     type_dirs: Sequence[str] = (),
                     mode: SuiteMode = SuiteMode.GATE) -> Generator[QueuePlace]:
    if not temporary.is_dir():
        raise GateRefused(f"gate temporary directory is missing: {temporary}")
    try:
        program: str | Sequence[str] = (mode.value, "--type-dirs", *type_dirs) if type_dirs else mode.value
        with queue_place(program, repo,
                         before_check=AdmissionHoldCheck(hold.wait_until_free, hold.admits)) as place:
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
        try:
            directory = build_hold.holder_directory()
            holds = build_hold.natedev_holds(directory)
            # Load the hold check here to avoid the GPU routing import cycle.
            caller_waits_on_hold = cast(Callable[[build_hold.NatedevHolds, Path], bool], getattr(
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
                    text=True, errors="replace", start_new_session=True, pass_fds=copies.COMMAND_LOCKS.get()))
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
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmSwap:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def process_memory_mib(roots: set[int]) -> dict[int, float]:
    """Sum resident and swapped memory of our child roots and descendants, never other jobs.

    Swap counts: a job that leaks under memory pressure keeps its old pages swapped out, so its
    RSS alone stays low while it grows (2026-10-18: 10 GiB resident of 28 GiB held).
    """
    parents: dict[int, int] = {}
    resident: dict[int, float] = {}
    on_mac = platform.system() == "Darwin"
    if on_mac:
        result = subprocess.run(["ps", "-ax", "-o", "pid=", "-o", "ppid=", "-o", "rss="], check=True,
                                capture_output=True, text=True, timeout=5)
        for line in result.stdout.splitlines():
            pid, parent, rss = map(int, line.split())
            parents[pid] = parent
            resident[pid] = rss
    else:
        page_kib = os.sysconf("SC_PAGE_SIZE") / 1024
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                pid = int(entry.name)
                parents[pid] = int(fields[1])
                resident[pid] = int(fields[21]) * page_kib
            except (OSError, ValueError, IndexError):
                continue
    totals: dict[int, float] = {}
    for root in roots:
        owned = {root}
        frontier = {root}
        while frontier:
            frontier = {pid for pid, parent in parents.items() if parent in frontier and pid not in owned}
            owned.update(frontier)
        resident_kib = sum(resident.get(pid, 0) for pid in owned)
        swap_kib = 0 if on_mac else sum(swapped_kib(pid) for pid in owned)
        totals[root] = (resident_kib + swap_kib) / 1024
    return totals


def slower_than_recorded(seconds: float, recorded: float) -> bool:
    return seconds >= recorded * SLOW_MODULE_FACTOR and seconds - recorded >= SLOW_MODULE_FLOOR_S


def gate_state_dir() -> Path:
    return land_runs.state_dir()


@dataclass(frozen=True)
class HeldGateToken:
    path: str
    device: int
    inode: int
    value: str


def signal_gate_group(pid: int, number: signal.Signals) -> None:
    try:
        process_group.send_process_group(pid, number)
    except ProcessLookupError:
        pass


def gate_pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def gate_group_is_live(pid: int, deadline: float) -> bool:
    """Check whether any group member can still use the gate's resources."""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Darwin can deny the probe when the group contains only zombies.
        pass
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return True
    try:
        result = subprocess.run(["ps", "-ax", "-o", "pgid=", "-o", "stat="], capture_output=True,
                                text=True, check=True, timeout=remaining)
        members = [line.split() for line in result.stdout.splitlines()]
        return any(int(group) == pid and not state.startswith("Z") for group, state in members)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise GateRefused(f"cannot check gate group {pid}: {error}") from error


def pause_gate_cleanup(deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(0.01, remaining))
    return True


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
    unresolved_groups: dict[int, str] = field(default_factory=dict)
    launches: list[GateLaunch] = field(default_factory=list)
    resources: ExitStack = field(default_factory=ExitStack, init=False, repr=False)
    admission: QueuePlace | UnreservedProgram = field(default_factory=UnreservedProgram, init=False, repr=False)
    private_directory: bool = field(default=False, init=False)

    def save(self) -> None:
        write_text_atomic(self.path, json.dumps({
            "repo": self.repo, "pid": self.pid, "start": self.start,
            "groups": self.groups, "unresolved_groups": self.unresolved_groups, "folders": self.folders,
            "tokens": [asdict(token) for token in self.tokens], "rollback": self.rollback,
            "rollback_head": self.rollback_head, "rollback_source": self.rollback_source,
            "finished": self.finished}) + "\n")

    def add_group(self, pid: int) -> None:
        identity = process_start(pid)
        if isinstance(identity, (Started, Zombie)):
            self.groups[pid] = identity.start
            _ = self.unresolved_groups.pop(pid, None)
        else:
            self.unresolved_groups[pid] = identity.reason if isinstance(identity, Unreadable) else "process start missing"
        self.save()

    def remember_spawn(self, pid: int) -> None:
        self.unresolved_groups[pid] = "process start not read"
        self.save()

    def remove_group(self, pid: int) -> None:
        if pid in self.groups or pid in self.unresolved_groups:
            _ = self.groups.pop(pid, None)
            _ = self.unresolved_groups.pop(pid, None)
            self.save()

    def has_unresolved_jobs(self) -> bool:
        return bool(self.groups or self.unresolved_groups
                    or any(launch.stage is not LaunchStage.REAPED for launch in self.launches))

    def has_pending_recovery(self) -> bool:
        return self.has_unresolved_jobs() or bool(self.tokens or self.rollback)

    def token(self, descriptor: int, value: bytes) -> HeldGateToken:
        status = os.fstat(descriptor)
        return HeldGateToken(os.environ.get("BUILDLOG_JOBSERVER_FIFO", "/dev/steve"),
                             status.st_dev, status.st_ino, value.hex())

    def recover(self) -> None:
        """Stop recorded groups, return tokens, and undo the merge."""
        if self.finished:
            return
        deadline = GateStopDeadline.start()
        for pid, reason in self.unresolved_groups.items():
            if (time.monotonic() >= deadline.final or gate_pid_exists(pid)
                    or gate_group_is_live(pid, deadline.final)):
                raise GateRefused(f"cannot recover gate group {pid}: unresolved start identity: {reason}")
        stopping: set[int] = set()
        for pid, start in self.groups.items():
            identity = process_start_before(pid, deadline.final)
            if isinstance(identity, Unreadable):
                raise GateRefused(f"cannot recover gate group {pid}: {identity.reason}")
            if isinstance(identity, (Started, Zombie)) and identity.start != start:
                continue
            if isinstance(identity, Gone) and gate_pid_exists(pid):
                raise GateRefused(f"cannot recover gate group {pid}: process start missing")
            signal_gate_group(pid, signal.SIGTERM)
            stopping.add(pid)
        while any(gate_pid_exists(pid) for pid in stopping) and pause_gate_cleanup(deadline.term):
            pass
        for pid in stopping:
            signal_gate_group(pid, signal.SIGKILL)
        # A later gate cannot reap the earlier gate's child.
        while stopping and time.monotonic() < deadline.final:
            stopping = {pid for pid in stopping if gate_pid_exists(pid) or gate_group_is_live(pid, deadline.final)}
            if not stopping or not pause_gate_cleanup(deadline.final):
                break
        if self.has_unresolved_jobs() and (stopping or time.monotonic() >= deadline.final):
            pids = sorted(self.groups.keys() | self.unresolved_groups.keys())
            raise GateRefused(f"cannot recover gate groups {pids} before the cleanup deadline")
        self.groups.clear()
        self.unresolved_groups.clear()
        self.save()
        while self.tokens:
            token = self.tokens[-1]
            with cancellation.defer_cleanup_signals():
                try:
                    descriptor = os.open(token.path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
                except FileNotFoundError:
                    descriptor = -1
                try:
                    if descriptor >= 0:
                        status = os.fstat(descriptor)
                        # The jobserver device reclaims tokens from a dead owner.
                        if (stat.S_ISFIFO(status.st_mode)
                                and (status.st_dev, status.st_ino) == (token.device, token.inode)):
                            _ = os.write(descriptor, bytes.fromhex(token.value))
                    _ = self.tokens.pop()
                    self.save()
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
        for folder in self.folders:
            report_retained_gate_folder(folder, "the gate owner ended")
        if self.rollback:
            repo = Path(self.repo)
            with gate_operation_lock(repo) as descriptor, ExitStack() as cleanup:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print(f"Recovered gate {self.pid}: rollback waits for the live gate in {repo}", flush=True)
                    return
                _ = cleanup.enter_context(scratch.copy_lock(repo))
                head = checked_git(repo, "rev-parse", "HEAD")
                if head not in (self.rollback, self.rollback_head):
                    parents = checked_git(repo, "rev-list", "--parents", "-n", "1", head).split()[1:]
                    if parents != [self.rollback, self.rollback_source]:
                        raise GateRefused(f"gate recovery kept {self.path}: HEAD {head} differs from the recorded merge")
                rollback_merge(repo, self.rollback)
                self.rollback = ""
                self.save()
            print(f"Recovered gate {self.pid}: merge undone, not pushed", flush=True)
        self.finish()

    def finish(self) -> None:
        """Keep the recovery record when it names retained folders."""
        if self.folders:
            self.finished = True
            self.save()
        else:
            self.path.unlink(missing_ok=True)
            if self.private_directory:
                with suppress(FileNotFoundError):
                    shutil.rmtree(self.path.parent)


def report_retained_gate_folder(folder: str, reason: str) -> None:
    print(f"kept for a manual removal list: {folder} (gate, {reason})", file=sys.stderr)


@dataclass(frozen=True)
class NoGateRecovery:
    """No gate owns resources in this calling context."""


ACTIVE_GATE_RECOVERY: ContextVar[GateRecovery | NoGateRecovery] = ContextVar(
    "merge_gate_recovery", default=NoGateRecovery())


RETAINED_GATE_RECOVERIES: dict[Path, GateRecovery] = {}
RETAINED_GATE_LOCK = threading.Lock()


@contextmanager
def gate_resource_scope(recovery: GateRecovery) -> Generator[ExitStack]:
    try:
        yield recovery.resources
    except BaseException as error:
        if recovery.has_unresolved_jobs():
            if isinstance(recovery.admission, QueuePlace):
                recovery.admission.record_failure(error)
            with RETAINED_GATE_LOCK:
                RETAINED_GATE_RECOVERIES[recovery.path] = recovery
            for folder in recovery.folders:
                report_retained_gate_folder(folder, "a gate launch remains unresolved")
        else:
            _ = recovery.resources.__exit__(type(error), error, error.__traceback__)
        raise
    else:
        recovery.resources.close()


def recover_retained_gate_runs() -> None:
    """Complete cleanup for earlier runs in this process before admitting a new run."""
    with RETAINED_GATE_LOCK, cancellation.defer_cleanup_signals():
        for path, recovery in tuple(RETAINED_GATE_RECOVERIES.items()):
            if recovery.pid != os.getpid():
                continue
            active = ACTIVE_GATE_RECOVERY.set(recovery)
            try:
                for launch in recovery.launches:
                    launch.stop_deadline = None
                clean_gate_launches(recovery)
                if recovery.has_unresolved_jobs():
                    raise GateRefused(f"gate jobs remain unresolved in {path}")
                if isinstance(recovery.admission, QueuePlace):
                    try:
                        recovery.admission.confirm_reservation_release()
                    except QueuePlaceRefused as error:
                        raise GateRefused(str(error)) from error
                recovery.resources.close()
                if recovery.rollback:
                    recovery.recover()
                    if recovery.rollback:
                        raise GateRefused(f"gate rollback remains pending in {path}")
                elif not recovery.has_pending_recovery():
                    recovery.finish()
                del RETAINED_GATE_RECOVERIES[path]
            finally:
                ACTIVE_GATE_RECOVERY.reset(active)


def gate_run_directory(repo: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(repo.resolve())).hexdigest()
    return gate_state_dir() / "active-runs" / identity


def recover_gate_runs(repo: Path) -> None:
    recover_retained_gate_runs()
    current = ACTIVE_GATE_RECOVERY.get()
    if isinstance(current, GateRecovery) and current.repo == str(repo.resolve()) and current.pid == os.getpid():
        return
    root = gate_state_dir() / "active-runs"
    if not root.exists():
        return
    for directory in sorted(root.iterdir()):
        if directory.is_dir():
            recover_gate_directory(directory)


def recover_gate_directory(directory: Path) -> None:
    """Recover dead owners while holding the directory lock."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        for path in sorted(directory.glob("*.json")):
            try:
                data = cast(dict[str, object], json.loads(path.read_text()))
            except FileNotFoundError:
                continue
            if data.get("finished") is True:
                continue
            pid, start = cast(int, data["pid"]), cast(str, data["start"])
            owner = process_start(pid)
            if isinstance(owner, Unreadable):
                raise GateRefused(f"cannot recover gate {pid}: {owner.reason}")
            if isinstance(owner, Started) and owner.start == start:
                continue
            groups = cast(dict[str, str], data["groups"])
            tokens = [HeldGateToken(cast(str, token["path"]), cast(int, token["device"]),
                                    cast(int, token["inode"]), cast(str, token["value"]))
                      for token in cast(list[dict[str, object]], data["tokens"])]
            folders = [entry if isinstance(entry, str) else cast(dict[str, str], entry)["path"]
                       for entry in cast(list[object], data["folders"])]
            recovery = GateRecovery(path, cast(str, data["repo"]), pid, start,
                                    {int(group): identity for group, identity in groups.items()},
                                    folders, tokens, cast(str, data["rollback"]),
                                    cast(str, data["rollback_head"]), cast(str, data["rollback_source"]))
            unresolved_groups = cast(dict[str, str], data.get("unresolved_groups", {}))
            recovery.unresolved_groups = {int(group): reason for group, reason in unresolved_groups.items()}
            active = ACTIVE_GATE_RECOVERY.set(recovery)
            try:
                recovery.recover()
            finally:
                ACTIVE_GATE_RECOVERY.reset(active)
    finally:
        os.close(descriptor)


@contextmanager
def gate_operation_lock(repo: Path) -> Generator[int]:
    """Keep one operation lock file for each checkout."""
    directory = gate_run_directory(repo)
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / "operation.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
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
        recovery.save()
        token = ACTIVE_GATE_RECOVERY.set(recovery)
        try:
            yield recovery
        finally:
            ACTIVE_GATE_RECOVERY.reset(token)
            if not recovery.has_pending_recovery():
                recovery.finish()


@contextmanager
def private_gate_recovery(repo: Path, parent: Path) -> Generator[GateRecovery]:
    """Keep a whole-machine run's recovery files in its own temporary directory."""
    recover_retained_gate_runs()
    current = ACTIVE_GATE_RECOVERY.get()
    if isinstance(current, GateRecovery) and current.repo == str(repo.resolve()) and current.pid == os.getpid():
        yield current
        return
    for retained in sorted(parent.glob("merge-gate-recovery-*")):
        record = retained / "run.json"
        if record.is_file():
            try:
                recover_gate_directory(retained)
            except FileNotFoundError:
                if retained.exists():
                    raise
            if not record.exists():
                shutil.rmtree(retained, ignore_errors=True)
    identity = process_start(os.getpid())
    if not isinstance(identity, Started):
        raise GateRefused("the gate has no readable process start")
    directory = Path(tempfile.mkdtemp(prefix="gate-recovery-", dir=parent))
    recovery = GateRecovery(directory / "run.json", str(repo.resolve()), os.getpid(), identity.start)
    recovery.private_directory = True
    try:
        with (directory / "operation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            recovery.save()
            token = ACTIVE_GATE_RECOVERY.set(recovery)
            try:
                yield recovery
            finally:
                ACTIVE_GATE_RECOVERY.reset(token)
    finally:
        if not recovery.has_pending_recovery():
            recovery.finish()


@contextmanager
def gate_temporary(recovery: GateRecovery, tool: str, parent: Path) -> Generator[Path]:
    cleanup = ExitStack()
    try:
        with cancellation.defer_cleanup_signals():
            request = build_folders.UniqueBuildFolder(f"{tool}-", build_folders.ExplicitBuildParent(parent))
            folder = build_folders.allocate_temporary_build_folder(request, cleanup)
            recovery.folders.append(str(folder))
            recovery.save()
    except BaseException:
        cleanup.close()
        raise
    try:
        yield folder
    finally:
        if not recovery.has_unresolved_jobs():
            try:
                cleanup.close()
            finally:
                try:
                    remaining = build_folders.temporary_allocation_entries(folder)
                except OSError:
                    report_retained_gate_folder(str(folder), "the gate could not confirm removal")
                else:
                    if folder in remaining:
                        report_retained_gate_folder(str(folder), "the gate could not remove its folder")
                    elif remaining:
                        paths = ", ".join(map(str, remaining))
                        report_retained_gate_folder(paths, "the gate could not remove its lease files")
                    else:
                        recovery.folders.remove(str(folder))
                        recovery.save()


def typecheck_venv_path() -> Path:
    return gate_state_dir() / "typecheck-venv"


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
        for argv in ([uv, "venv", "--clear", str(venv)],
                     [uv, "pip", "install", "--python", str(python), *TYPECHECK_REQUIREMENTS]):
            try:
                built = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
            except (OSError, subprocess.TimeoutExpired) as error:
                return f"type-check venv missing: {error}; build it with: {command}"
            if built.returncode:
                return f"type-check venv missing: {failure_detail(built)}; build it with: {command}"
        _ = stamp.write_text(wanted)
        print(f"Type-check venv built: {venv}", flush=True)
        return python


def read_measures(path: Path) -> dict[str, float]:
    try:
        value = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: float(seconds) for key, seconds in cast(dict[object, object], value).items()
            if isinstance(key, str) and isinstance(seconds, (int, float)) and seconds >= 0}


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


def reap_gate_job(job: RunningGateJob) -> None:
    """Collect the leader's status and CPU once, including children it waited for."""
    if job.process.returncode is None:
        with cancellation.defer_cleanup_signals():
            pid, status, usage = os.wait4(job.process.pid, os.WNOHANG)
            if pid:
                job.process.returncode = os.waitstatus_to_exitcode(status)
                job.cpu_seconds = usage.ru_utime + usage.ru_stime


def job_launch(job: RunningGateJob) -> GateLaunch:
    if job.launch is None:
        launch = GateLaunch(stage=LaunchStage.RELEASED)
        launch.attach_job(job)
    assert job.launch is not None
    return job.launch


def reap_launch_child(launch: GateLaunch) -> bool:
    child = launch.child
    if isinstance(child, AwaitingGateChild):
        return True
    if launch.job is not None:
        reap_gate_job(launch.job)
    elif child.returncode is None:
        pid, status = os.waitpid(child.pid, os.WNOHANG)
        if pid:
            child.returncode = os.waitstatus_to_exitcode(status)
    return child.returncode is not None


def kill_gate_launch(launch: GateLaunch) -> None:
    if launch.stage is LaunchStage.KILL_SENT:
        return
    if not isinstance(launch.child, AwaitingGateChild):
        signal_gate_group(launch.child.pid, signal.SIGKILL)
    launch.stage = LaunchStage.KILL_SENT
    launch.owner_pipe.close()


def stop_gate_launches(launches: Sequence[GateLaunch], *, kill_now: bool = False) -> None:
    """Stop owned groups and reap their leaders before one deadline."""
    recovery = ACTIVE_GATE_RECOVERY.get()
    with cancellation.defer_cleanup_signals():
        active = [launch for launch in launches if launch.stage is not LaunchStage.REAPED]
        if not active:
            return
        deadlines = [launch.stop_deadline for launch in active if launch.stop_deadline is not None]
        deadline = min(deadlines, key=lambda stop: stop.final) if deadlines else GateStopDeadline.start()
        for launch in active:
            launch.stop_deadline = deadline
            if kill_now or launch.stage is LaunchStage.WAITING:
                kill_gate_launch(launch)
            elif launch.stage is LaunchStage.RELEASED and not isinstance(launch.child, AwaitingGateChild):
                signal_gate_group(launch.child.pid, signal.SIGTERM)
                launch.stage = LaunchStage.TERM_SENT
        terminating = [launch for launch in active if launch.stage is LaunchStage.TERM_SENT]
        while terminating and time.monotonic() < deadline.final:
            terminating = [launch for launch in terminating
                           if time.monotonic() >= deadline.final or not reap_launch_child(launch)]
            if not terminating or not pause_gate_cleanup(deadline.term):
                break
        for launch in active:
            kill_gate_launch(launch)
        while active and time.monotonic() < deadline.final:
            for launch in active[:]:
                if time.monotonic() >= deadline.final:
                    break
                child = launch.child
                if not reap_launch_child(launch):
                    continue
                if not isinstance(child, AwaitingGateChild) and gate_group_is_live(child.pid, deadline.final):
                    continue
                if time.monotonic() >= deadline.final:
                    break
                if isinstance(recovery, GateRecovery) and not isinstance(child, AwaitingGateChild):
                    recovery.remove_group(child.pid)
                launch.stage = LaunchStage.REAPED
                active.remove(launch)
            if active and not pause_gate_cleanup(deadline.final):
                break
        if active:
            pids = [launch.child.pid for launch in active if not isinstance(launch.child, AwaitingGateChild)]
            raise GateRefused(f"cannot stop and reap gate groups {pids} before the cleanup deadline")


def kill_job_group(job: RunningGateJob) -> None:
    stop_gate_launches([job_launch(job)], kill_now=True)


def stop_gate_jobs(jobs: Sequence[RunningGateJob]) -> None:
    stop_gate_launches([job_launch(job) for job in jobs])


def release_gate_launch(recovery: GateRecovery, launch: GateLaunch) -> None:
    launch.release_resources()
    recovery.launches.remove(launch)


def clean_gate_launches(recovery: GateRecovery) -> None:
    try:
        stop_gate_launches(recovery.launches)
    finally:
        for launch in recovery.launches[:]:
            if launch.stage is LaunchStage.REAPED:
                release_gate_launch(recovery, launch)


def read_time_limit(vcpus: int, modules: Sequence[str], jobs: int,
                    targeted: bool) -> gate_record.GateTimeLimit | gate_record.NoGateTimeLimit:
    """Read the report index and rebuild an index without the vCPU column."""
    from scripts.buildlog import index

    path = index.index_path()
    if not path.exists() and not any(store.root().glob("*/*.jsonl")):
        with closing(sqlite3.connect(":memory:")) as connection:
            index.create_schema(connection)
            return gate_record.history_time_limit(connection, vcpus, modules, jobs, targeted)
    _ = index.update()
    with closing(sqlite3.connect(index.read_only_path_uri(path), uri=True)) as connection:
        return gate_record.history_time_limit(connection, vcpus, modules, jobs, targeted)


def failure_log_tail(output: str) -> str:
    """Keep the same output limit as the saved failure log."""
    limit = conf.read("test_times").whole("GATE_FAILURE_LOG_KIB") * 1024
    return output.encode("utf-8")[-limit:].decode("utf-8", errors="replace")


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
    details = [f"--- {job.suite}/{job.module} exit={job.returncode} ---\n{failure_log_tail(job.output)}"
               for job in failed if job.returncode]
    details.extend(f"--- {job.suite}/{job.module} stopped ---\n{failure_log_tail(job.log.read_text(errors="replace"))}"
                   for job in running)
    report = "\n".join([report, *details])
    print(report, flush=True)
    return report


def one_minute_load() -> float:
    return os.getloadavg()[0]


def module_order(modules: Sequence[tuple[str, Path]], timings: dict[str, float],
                 repo: Path) -> list[tuple[str, Path]]:
    """`modules` in start order: modules with no recorded time first, then the slowest recorded first."""
    return sorted(modules, key=lambda item: (f"{item[0]}/{test_module_name(repo, *item)}" in timings,
                                             -timings.get(f"{item[0]}/{test_module_name(repo, *item)}", 0)))


@gate_failure_boundary()
def start_gate_job(suite: str, path: Path, argv: Sequence[str], repo: Path,
                   environment: dict[str, str], log: Path, *,
                   kind: GateJobKind = GateJobKind.TEST_MODULE) -> RunningGateJob:
    module = test_module_name(repo, suite, path)
    started = time.monotonic()
    started_at = time.time()
    recovery = ACTIVE_GATE_RECOVERY.get()
    scheduled = ACTIVE_GATE_LAUNCH.get()
    launch = GateLaunch() if scheduled is None else scheduled
    type_check = kind is GateJobKind.TYPE_CHECK
    watcher = WATCH_GATE_OWNER if type_check or sys.platform == "darwin" else ""
    shell = WAIT_FOR_GATE_OWNER + watcher + RUN_GATE_JOB
    bootstrap = EXEC_GATE_COMMAND if type_check else SUITE_BOOTSTRAP
    command = [str(python_shim(repo)), "-c", bootstrap, *argv]
    try:
        with cancellation.defer_cleanup_signals(), ExitStack() as start:
            if scheduled is None and isinstance(recovery, GateRecovery):
                recovery.launches.append(launch)
            output = launch.resources.enter_context(log.open("w+"))
            reader, writer = os.pipe()
            _ = start.callback(os.close, reader)
            _ = launch.owner_pipe.callback(os.close, writer)
            process = subprocess.Popen(["/bin/sh", "-c", shell, "gate-job", *command],
                                       cwd=repo, env={**environment, "GATE_PARENT_PID": str(os.getpid())},
                                       stdin=reader, stdout=output, stderr=subprocess.STDOUT, text=True,
                                       start_new_session=True, pass_fds=copies.COMMAND_LOCKS.get())
            launch.child = process
            if isinstance(recovery, GateRecovery):
                recovery.remember_spawn(process.pid)
        job = RunningGateJob(suite, path, process, started, started_at, output, log, module, kind=kind)
        launch.attach_job(job)
        if isinstance(recovery, GateRecovery):
            recovery.add_group(process.pid)
            if process.pid in recovery.unresolved_groups:
                raise GateRefused(f"cannot start gate group {process.pid}: {recovery.unresolved_groups[process.pid]}")
        with cancellation.defer_cleanup_signals():
            _ = os.write(writer, b"start\n")
            launch.stage = LaunchStage.RELEASED
        return job
    except BaseException:
        if scheduled is None:
            failure = ACTIVE_GATE_FAILURE.get()
            assert failure is not None
            failure.begin_cleanup()
            try:
                stop_gate_launches([launch])
                if isinstance(recovery, GateRecovery) and launch in recovery.launches:
                    release_gate_launch(recovery, launch)
                else:
                    launch.release_resources()
            except BaseException as error:
                failure.cleanup_failure = error
                raise
        raise


def test_module_environment(root: Path, environment: dict[str, str]) -> dict[str, str]:
    """Give a module a private build log and tripwires for tools and live memory."""
    buildlog = root / "buildlog"
    buildlog.mkdir()
    tools = root / "build-tool-tripwires"
    tools.mkdir()
    marker = root / "build-tool-calls.jsonl"
    script = f"""#!{Path(__file__).resolve().parents[1] / "lib/py"}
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
    return {**environment, "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1",
            "CARGO_TARGET_DIR": cargo, "CARGO_BUILD_BUILD_DIR": cargo,
            "HERDR_BIN": TEST_HERDR_BIN,
            "STAFF_FILE": str(root / "staff.json"),
            "HERDR_PANE_RECORD_DIR": str(root / "herdr-panes"),
            "BUILDLOG_DIR": str(buildlog),
            session_folder.ROOT_ENV: str(root / "session"),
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
    times = (gate_record.TimingNotApplicable() if job.kind is GateJobKind.TYPE_CHECK
             else gate_record.read_module_times(job.log.parent / "test-times.json"))
    shutil.rmtree(job.log.parent)
    if job.killed_for:
        captured = f"{job.killed_for}\n{captured}"
    # Python 3.13 returns 5 for empty helper modules; import errors still return 1.
    if status == 5 and re.search(r"^Ran 0 tests in", captured, re.MULTILINE) and "NO TESTS RAN" in captured:
        status = 0
    if job.kind is GateJobKind.TYPE_CHECK:
        status = 0 if status == 0 and re.search(r"^0 errors, 0 warnings, 0 notes\s*$", captured, re.MULTILINE) else 1
    if (job.memory_stopped or job.killed_for.startswith("time limit")) and status == 0:
        status = 1
    tripwire_tripped = bool(calls or readings)
    if tripwire_tripped:
        status = 1
    return GateJobResult(job.suite, job.module, status, seconds, captured, job.killed_for,
                         tripwire_tripped, job.kind, job.cpu_seconds, times, job.peak_memory_mib,
                         memory_stopped=job.memory_stopped,
                         wall_clock=gate_record.WallClockSpan(job.started_at, time.time()))


@dataclass(frozen=True)
class CleanTestTree:
    tree: str
    commit: str


@dataclass(frozen=True)
class UnrecordableTestTree:
    reason: str
    dirty_paths: tuple[str, ...] = ()


def clean_test_tree(repo: Path) -> CleanTestTree | UnrecordableTestTree:
    try:
        paths = sorted(affected_modules.dirty_paths(repo))
    except affected_modules.GraphError as error:
        raise GateRefused(str(error)) from error
    if paths:
        return UnrecordableTestTree("checkout is dirty", tuple(paths))
    return CleanTestTree(checked_git(repo, "rev-parse", "HEAD^{tree}"), checked_git(repo, "rev-parse", "HEAD"))


@dataclass
class PassedTreeLedger:
    repo: Path
    source: Literal["tests-only", "checkpoint"]
    tree: CleanTestTree | UnrecordableTestTree
    suites: list[str]
    unavailable: bool = False

    @property
    def path(self) -> Path:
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
        if isinstance(self.tree, UnrecordableTestTree):
            return False
        try:
            for record in reversed(self.records()):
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
            for record in records:
                if (record.get("kind", "full") != "full" or record["host"] != host_name()
                        or record["suites"] != self.suites):
                    continue
                commit = cast(str, record["commit"])
                if not git(self.repo, "merge-base", "--is-ancestor", commit, "HEAD").returncode:
                    return CertifiedBase(commit, cast(str, record["at"]))
        except (OSError, ValueError) as error:
            self.report_error(error)
        return NoCertifiedBase()

    def record_pass(self, selection: AffectedSelection | FullSuite) -> None:
        if self.unavailable or isinstance(self.tree, UnrecordableTestTree):
            return
        try:
            # A changed HEAD or a test that leaves edits must not certify a
            # tree that differs from the clean tree at the start of the run.
            ending = clean_test_tree(self.repo)
            if not isinstance(ending, CleanTestTree) or ending.tree != self.tree.tree:
                return
            record = {"tree": self.tree.tree, "commit": self.tree.commit,
                      "at": datetime.now(UTC).isoformat(), "host": host_name(),
                      "checkout": str(self.repo.resolve()), "suites": self.suites, "source": self.source,
                      "kind": "full" if isinstance(selection, FullSuite) else "affected"}
            if isinstance(selection, FullSuite):
                record["reason"] = selection.reason
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as ledger:
                line = (json.dumps(record) + "\n").encode("utf-8")
                if os.write(ledger.fileno(), line) != len(line):
                    raise OSError("incomplete test pass write")
        except (GateRefused, OSError, ValueError) as error:
            self.report_error(error)


@dataclass(frozen=True)
class NoFullRunRequired:
    pass


def full_required() -> FullSuite | NoFullRunRequired:
    marker = gate_state_dir() / "full-required"
    try:
        value = cast(dict[str, object], json.loads(marker.read_text()))
        return FullSuite(f"last nightly run was red ({value['tree']}, {value['at']})")
    except FileNotFoundError:
        return NoFullRunRequired()
    except (OSError, ValueError, KeyError, TypeError) as error:
        return FullSuite(f"last nightly run was red (unreadable marker: {error})")


def report_selection(selection: AffectedSelection | FullSuite, total: int) -> None:
    if isinstance(selection, FullSuite):
        print(f"full suite: {selection.reason}", flush=True)
        return
    when = datetime.fromisoformat(selection.base.at).astimezone(user_zone()).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"affected: {len(selection.modules)} of {total} modules (base {selection.base.commit[:12]}, {when}), "
          + f"{len(selection.changed_files)} changed files", flush=True)
    if len(selection.modules) <= 10:
        print(", ".join(f"{path.parent.name}/{path.name}" for path in selection.modules) or "(none)", flush=True)


def select_targeted_modules(repo: Path, tested_tree: CleanTestTree | UnrecordableTestTree,
                            modules: Sequence[tuple[str, Path]], *,
                            source: Literal["tests-only", "checkpoint"] = "tests-only"
                            ) -> tuple[AffectedSelection | FullSuite, PassedTreeLedger]:
    """Select affected tests against the tree that the caller will test."""
    if not modules:
        raise GateRefused("the test list is empty")
    ledger = PassedTreeLedger(repo, source, tested_tree, sorted({suite for suite, _ in modules}))
    dirty = set(tested_tree.dirty_paths) if isinstance(tested_tree, UnrecordableTestTree) else set[str]()
    selection = select_affected(repo, ledger.certified_base(), [path for _, path in modules], dirty,
                                state_dir=gate_state_dir())
    report_selection(selection, len(modules))
    return selection, ledger


def record_gate_run(ledger: PassedTreeLedger, executions: Sequence[GateJobResult],
                    results: Sequence[GateJobResult], suite_started: dict[str, float],
                    suite_finished: dict[str, float], *, started_at: float, wall_s: float,
                    hold_wait_s: float, selection: AffectedSelection | FullSuite | SelectedModules, reused: bool,
                    reason: str, status: int, max_jobs: int, peak_mib: float, cap_mib: float,
                    aborted: bool, mode: SuiteMode) -> None:
    """Build one gate record without changing the gate verdict."""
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
            "tree": ledger.tree.tree if isinstance(ledger.tree, CleanTestTree) else "",
            "source": ledger.source, "step": mode.value, "aborted": aborted,
            "dirty": isinstance(ledger.tree, UnrecordableTestTree),
            "dirty_paths": list(ledger.tree.dirty_paths[:50]) if isinstance(ledger.tree, UnrecordableTestTree) else [],
            "dirty_path_count": len(ledger.tree.dirty_paths) if isinstance(ledger.tree, UnrecordableTestTree) else 0,
            "suites": suites, "modules": modules, "slow_test_s": slow_test_s,
        }
    except Exception as error:
        gate_record.report_not_written(error)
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


def gate_test_parent(tmpfs: Path) -> Path:
    """Return the parent of the merge gate test fixtures."""
    return tmpfs / "merge-gate-tests"


def report_retained_gate_test_folders(tmpfs: Path) -> None:
    try:
        folders = sorted(gate_test_parent(tmpfs).iterdir())
    except FileNotFoundError:
        return
    for folder in folders:
        if not folder.is_symlink() and folder.is_dir():
            report_retained_gate_folder(str(folder), "an earlier test fixture created this folder")


@gate_failure_boundary()
def run_suites(repo: Path, type_dirs: Sequence[str] = (),
               module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S,
               max_running_jobs: int = DEFAULT_MAX_RUNNING_JOBS, *,
               source: Literal["tests-only", "checkpoint"] = "tests-only", full: bool = False,
               mode: SuiteMode = SuiteMode.GATE,
               machine: SharedMachine | WholeMachine = SHARED_MACHINE,
               selected: AllModules | SelectedModules = ALL_MODULES,
               time_limit: gate_record.GateTimeLimit | gate_record.NoGateTimeLimit | gate_record.ReadGateTimeLimit = gate_record.READ_GATE_TIME_LIMIT) -> GateRun:
    shared = isinstance(machine, SharedMachine)
    if shared:
        recover_gate_runs(repo)
    governor_gib = merge_gate_governor_gib() if shared else 0.0
    try:
        memory_stop_reruns = conf.read("gate").whole("memory_stop_reruns") if shared else 0
    except conf.Unusable as error:
        raise GateRefused(str(error)) from error
    if isinstance(machine, WholeMachine):
        max_running_jobs = os.cpu_count() or 1
    if module_time_limit_s <= 0:
        raise GateRefused("module time limit must be positive")
    if max_running_jobs <= 0:
        raise GateRefused("running job limit must be positive")
    absent = [name for name in type_dirs if not (repo / name).exists()]
    if absent:
        raise GateRefused(f"type dirs not found under {repo}: {', '.join(absent)}")
    modules = discover_test_modules(repo)
    if not modules:
        raise GateRefused("the test list is empty")
    module_count = len(modules)
    if isinstance(selected, SelectedModules):
        paths = set(selected.paths)
        discovered = {str(path.relative_to(repo)) for _, path in modules}
        if not paths <= discovered:
            raise GateRefused('selected modules are absent from the tested tree')
        modules = [(suite, path) for suite, path in modules if str(path.relative_to(repo)) in paths]
    runner = module_runner(repo)
    tmpfs = build_folders.tmpfs_temporary_parent()
    if not tmpfs.is_dir() or not os.access(tmpfs, os.W_OK):
        raise GateRefused(f"the test runner requires a writable gate folder at {tmpfs}")
    report_retained_gate_test_folders(tmpfs)
    hold = BuildHoldWait() if shared else None
    if hold is not None:
        hold.wait_until_free()
    suites = sorted({suite for suite, _ in modules})
    ledger: PassedTreeLedger | None = None
    required: FullSuite | NoFullRunRequired = NoFullRunRequired()
    reused = False
    selection: AffectedSelection | FullSuite | SelectedModules = (
        selected if isinstance(selected, SelectedModules) else FullSuite("whole machine"))
    if shared:
        try:
            tested_tree = clean_test_tree(repo)
        except (GateRefused, OSError) as error:
            tested_tree = UnrecordableTestTree(str(error))
            print(f"Test tree unavailable; tests cannot be reused or recorded: {str(error).replace(chr(10), '; ')}", flush=True)
        if isinstance(tested_tree, UnrecordableTestTree) and tested_tree.dirty_paths:
            print(f"Dirty checkout: {len(tested_tree.dirty_paths)} paths", flush=True)
        ledger = PassedTreeLedger(repo, source, tested_tree, suites)
        if isinstance(selected, AllModules):
            required = full_required() if mode is SuiteMode.GATE else NoFullRunRequired()
            reused = not full and isinstance(required, NoFullRunRequired) and ledger.reuse()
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
                if mode is SuiteMode.GATE or full:
                    report_selection(selection, len(modules))
                if isinstance(selection, AffectedSelection):
                    selected_paths = set(selection.modules)
                    modules = [(suite, path) for suite, path in modules if path in selected_paths]
        print(f"Runner: {len(modules)} modules, memory governor {governor_gib:g} GiB", flush=True)
    else:
        print(f"Runner: {len(modules)} modules, whole machine, {max_running_jobs} CPUs", flush=True)
    if isinstance(time_limit, gate_record.ReadGateTimeLimit):
        try:
            time_limit = read_time_limit(
                os.cpu_count() or 1, [str(path.relative_to(repo)) for _, path in modules],
                max_running_jobs, mode is SuiteMode.TARGETED and not full)
        except conf.Unusable as error:
            raise GateRefused(str(error)) from error
    if isinstance(time_limit, gate_record.NoGateTimeLimit):
        print(f"Gate time limit disabled: {time_limit.reason}", flush=True)
    scope_prefix = suite_scope_prefix() if shared else []
    state_directory = gate_state_dir() if shared else tmpfs
    timings_path = state_directory / "module_seconds.json"
    timings = read_measures(timings_path) if isinstance(machine, SharedMachine) else machine.module_seconds.copy()
    cpu_path = state_directory / "module_cpu_seconds.json"
    cpu_measures = read_measures(cpu_path) if shared else {}
    run_cpu: dict[str, float] = {}
    types_peaks_path = state_directory / "types_peak_mib.json"
    types_peaks = read_measures(types_peaks_path) if shared else {}
    types_key = " ".join(type_dirs)
    module_peaks_path = state_directory / "module_peak_mib.json"
    module_peaks = read_measures(module_peaks_path) if shared else {}
    recorded_peaks = RecordedJobPeaks(module_peaks.copy(), types_peaks.copy(), types_key)
    slow_modules: list[str] = []
    history_path = state_directory / "module_history.json"
    history = read_history(history_path) if shared else {}
    pending = deque(GateJobRequest(suite, path, test_module_name(repo, suite, path))
                    for suite, path in (module_order(modules, timings, repo) if not reused else []))
    running: list[RunningGateJob] = []
    results: list[GateJobResult] = []
    executions: list[GateJobResult] = []
    job_started = False
    first_runs: dict[tuple[str, str], GateJobResult] = {}
    memory_reruns: dict[tuple[str, str], int] = {}
    rerunning = False
    suite_started: dict[str, float] = {}
    suite_finished: dict[str, float] = {}
    admission = SampledRSSAdmission(governor_gib * 1024) if shared else None
    largest_module_peak_mib = 0.0
    largest_module = ""
    starting_load = one_minute_load()
    maximum_load = starting_load
    python = os.environ.get("GATE_PYTHON", str(python_shim(repo)))
    reason = selection.reason if isinstance(selection, FullSuite) and not reused else ""
    elapsed = 0.0
    time_limit_report = ""

    def can_retry_memory_stop(result: GateJobResult) -> bool:
        return (result.memory_stopped and result.returncode != 0 and not result.tripwire_tripped
                and memory_reruns.get((result.suite, result.module), 0) < memory_stop_reruns)

    def record(status: int, aborted: bool) -> None:
        if ledger is None or hold is None or admission is None:
            return
        waited = hold.waited_s()
        wall_s = time.monotonic() - began - (waited - initial_hold_seconds) if aborted else elapsed
        record_gate_run(ledger, executions, results, suite_started, suite_finished, started_at=started_at,
                        wall_s=wall_s, hold_wait_s=waited, selection=selection, reused=reused,
                        reason=reason, status=status, max_jobs=max_running_jobs, peak_mib=admission.peak_mib,
                        cap_mib=admission.governor_mib, aborted=aborted, mode=mode)

    failure = ACTIVE_GATE_FAILURE.get()
    assert failure is not None

    @contextmanager
    def record_on_abort() -> Generator[None, None, None]:
        try:
            yield
        except BaseException:
            if job_started:
                record(1, aborted=True)
            raise

    # Use the existing folder keys until the folder migration.
    folder_tool = "merge-gate" if mode is SuiteMode.GATE else "targeted-test"
    with ((gate_recovery(repo) if shared else private_gate_recovery(repo, tmpfs)) as recovery,
          record_on_abort(), gate_resource_scope(recovery) as resources):
        temporary = resources.enter_context(gate_temporary(recovery, folder_tool, tmpfs))
        reservation = (resources.enter_context(gate_reservation(repo, temporary, hold, type_dirs=type_dirs, mode=mode))
                       if hold is not None else None)
        recovery.admission = reservation if reservation is not None else UnreservedProgram()
        cpu_pool = resources.enter_context(shared_cpu_pool()) if shared else NoSharedCPU()
        # The wall time and the time limit start here, after the queue admits the gate.
        began = time.monotonic()
        started_at = datetime.now(UTC).timestamp()
        deadline = began + time_limit.seconds if isinstance(time_limit, gate_record.GateTimeLimit) else float("inf")
        initial_hold_seconds = hold.seconds if hold is not None else 0.0
        environment = {**os.environ, "TMPDIR": str(temporary), "BUILDLOG_CALLER": mode.value}
        _ = environment.pop("PYTHONPATH", None)
        types_python = typecheck_python() if type_dirs else ""
        types_suite, types_module = gate_record.TYPE_CHECK_JOB
        if isinstance(types_python, Path):
            pending.appendleft(GateJobRequest(types_suite, repo / types_module, types_module, GateJobKind.TYPE_CHECK))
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
            while pending or running:
                for job in running[:]:
                    reap_gate_job(job)
                    status = job.process.returncode
                    if status is None and not job.killed_for and time.monotonic() - job.started >= module_time_limit_s:
                        job.killed_for = f"killed: still running after {module_time_limit_s:g} s, the module time limit"
                        print(f"{job.suite}/{job.module} {job.killed_for}", flush=True)
                        stop_gate_jobs([job])
                        status = job.process.returncode
                    if status is None:
                        continue
                    result = finish_gate_job(job, status)
                    executions.append(result)
                    release_gate_launch(recovery, job_launch(job))
                    running.remove(job)
                    if admission is not None:
                        admission.release(job.process.pid)
                    if result.memory_stopped:
                        tell_memory_stop(repo, job, governor_gib, mode, can_retry_memory_stop(result))
                    if not shared and result.returncode:
                        print(f"--- {result.suite}/{result.module} exit={result.returncode} ---\n"
                              + failure_log_tail(result.output) + "\n--- end module failure ---", flush=True)
                    if not shared:
                        print(f"{result.suite}/{result.module} exit={result.returncode} seconds={result.seconds:.2f}"
                              + (" stopped" if result.killed_for else ""), flush=True)
                    cpu_key = f"{job.suite}/{result.module}"
                    run_cpu[cpu_key] = run_cpu.get(cpu_key, 0.0) + result.cpu_seconds
                    if status < 0 and not job.killed_for and not result.tripwire_tripped and hold is not None and not hold.admits():
                        executions[-1] = replace(result, restart="hold")
                        pending.appendleft(requests[(job.kind, job.suite, job.module)])
                        print(f"{job.suite}/{result.module}: stopped during a natedev hold; queued again", flush=True)
                        continue
                    progress_done += 1
                    publish_progress()
                    if not job.killed_for:
                        cpu_measures[cpu_key] = result.cpu_seconds
                    if not job.killed_for and job.peak_memory_mib:
                        if job.kind is GateJobKind.TYPE_CHECK:
                            types_peaks[types_key] = job.peak_memory_mib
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
                    if job.kind is GateJobKind.TEST_MODULE:
                        suite_finished[job.suite] = job.started + result.seconds
                now = time.monotonic()
                hold_seconds_now = hold.waited_s() - initial_hold_seconds if hold is not None else 0.0
                if (pending or running) and now >= deadline + hold_seconds_now and not time_limit_report:
                    time_limit_report = stop_at_time_limit(running, results, began + hold_seconds_now,
                                                           deadline + hold_seconds_now)
                    reason = "time limit"
                    for request in pending:
                        result = GateJobResult(request.suite, request.module, 124, 0,
                                               "did not start before the time limit", time_limit_report, kind=request.kind)
                        position = next((i for i, previous in enumerate(results)
                                         if (previous.kind, previous.suite, previous.module)
                                         == (result.kind, result.suite, result.module)), len(results))
                        if position == len(results):
                            results.append(result)
                        executions.append(result)
                    pending.clear()
                if admission is not None and admission.sample_due(now):
                    maximum_load = max(maximum_load, one_minute_load())
                    sample = process_memory_mib({os.getpid(), *(job.process.pid for job in running)})
                    admission.observe(time.monotonic(), sample.get(os.getpid(), 0.0),
                                      {job.process.pid: sample.get(job.process.pid, 0.0) for job in running})
                    if reservation is not None:
                        reservation.observe(int(admission.peak_mib * (1 << 20)), int(admission.latest_mib * (1 << 20)))
                    for job in running:
                        measured = sample.get(job.process.pid, 0.0)
                        job.peak_memory_mib = max(job.peak_memory_mib, measured)
                        if job.kind is GateJobKind.TEST_MODULE and measured > largest_module_peak_mib:
                            largest_module_peak_mib = measured
                            largest_module = f"{job.suite}/{job.module}"
                        if (job.kind is GateJobKind.TEST_MODULE and not job.killed_for
                                and measured > admission.governor_mib):
                            job.memory_stopped = True
                            job.killed_for = (f"killed: peak memory {job.peak_memory_mib / 1024:.3f} GiB "
                                              f"exceeds the memory limit of {governor_gib:g} GiB")
                            print(f"{job.suite}/{job.module} {job.killed_for}", flush=True)
                            stop_gate_jobs([job])
                while (pending and len(running) < max_running_jobs
                       and (admission is None or admission.admits(recorded_peaks.reservation_mib(pending[0])))
                       and (not rerunning or not running)):
                    if hold is not None and not hold.admits():
                        if not running:
                            hold.wait_until_free()
                        break
                    if isinstance(cpu_pool, SharedCPUPool):
                        slot = cpu_pool.try_acquire()
                        if isinstance(slot, WaitingForCPU):
                            if running:
                                break
                            cpu_pool.deadline = deadline + hold_seconds_now
                            try:
                                slot = cpu_pool.acquire()
                            except TimeoutError:
                                break
                            if hold is not None and not hold.admits():
                                slot.release()
                                hold.wait_until_free()
                                break
                    else:
                        slot = cpu_pool
                    with cancellation.defer_cleanup_signals():
                        launch = GateLaunch(slot=slot)
                        recovery.launches.append(launch)
                        if isinstance(slot, SharedCPUSlot):
                            slot.owned_by_launch = True
                    request = pending.popleft()
                    suite, path = request.suite, request.path
                    root = build_folders.allocate_tool_folder(f"{suite}-{path.stem}", temporary, launch.resources)
                    log = root / "output.log"
                    job_environment = ({**environment, "TMPDIR": str(root)} if request.kind is GateJobKind.TYPE_CHECK
                                       else test_module_environment(root, environment))
                    if request.kind is GateJobKind.TYPE_CHECK:
                        _ = job_environment.pop("BUILDLOG_LIVE_MEMORY_TRIPWIRE", None)
                    argv = ([os.environ.get("GATE_BASEDPYRIGHT", "basedpyright"), "--pythonpath", str(types_python),
                             *type_dirs]
                            if request.kind is GateJobKind.TYPE_CHECK else
                            [*scope_prefix, python, str(runner), str(path.parent), path.name])
                    active_launch = ACTIVE_GATE_LAUNCH.set(launch)
                    try:
                        if request.kind is GateJobKind.TYPE_CHECK:
                            job = start_gate_job(suite, path, argv, repo, job_environment, log, kind=request.kind)
                        else:
                            job = start_gate_job(suite, path, argv, repo, job_environment, log)
                    finally:
                        ACTIVE_GATE_LAUNCH.reset(active_launch)
                    if job.launch is None:
                        with cancellation.defer_cleanup_signals():
                            launch.attach_job(job)
                            launch.stage = LaunchStage.RELEASED
                    running.append(job)
                    if not shared:
                        print(f"Starting module: {job.suite}/{job.module}", flush=True)
                    job_started = True
                    if job.kind is GateJobKind.TEST_MODULE:
                        _ = suite_started.setdefault(suite, job.started)
                    if admission is not None:
                        admission.reserve(job.process.pid, recorded_peaks.reservation_mib(request))
                if not time_limit_report and (shared or isinstance(selected, SelectedModules)) and not pending and not running:
                    failed = [] if rerunning else [result for result in results
                              if result.kind is GateJobKind.TEST_MODULE and result.returncode and not result.killed_for
                              and not result.tripwire_tripped]
                    if len(failed) > RERUN_LIMIT:
                        print(f"{len(failed)} modules failed; this is a real breakage, not load; no ordinary reruns", flush=True)
                        failed = []
                    memory_failed = [result for result in results if can_retry_memory_stop(result)]
                    for result in memory_failed:
                        key = (result.suite, result.module)
                        memory_reruns[key] = memory_reruns.get(key, 0) + 1
                    rerunning = True
                    for result in [*failed, *memory_failed]:
                        _ = first_runs.setdefault((result.suite, result.module), result)
                        pending.append(requests[(result.kind, result.suite, result.module)])
                    if pending and reservation is not None:
                        progress_total = 0
                        progress_profile.clear_counter(reservation.sidecar)
                if running or pending:
                    time.sleep(0.05)
        except BaseException:
            failure.begin_cleanup()
            job_started = job_started or any(not isinstance(launch.child, AwaitingGateChild)
                                             for launch in recovery.launches)
            try:
                clean_gate_launches(recovery)
            except BaseException as error:
                failure.cleanup_failure = error
                raise
            raise
        finally:
            if shared and failure.cleanup_failure is None:
                save_measures(timings_path, timings)
                save_measures(cpu_path, cpu_measures)
                save_measures(types_peaks_path, types_peaks)
                save_measures(module_peaks_path, module_peaks)
                save_measures(history_path, history)
        if reservation is not None:
            reservation.status = int(any(result.returncode for result in results))
    hold_seconds = hold.seconds if hold is not None else 0.0
    peak_mib = admission.peak_mib if admission is not None else 0.0
    elapsed = time.monotonic() - began - (hold_seconds - initial_hold_seconds)
    coverage = ModuleCoverage.COMPLETE if len(modules) == module_count else ModuleCoverage.SUBSET
    run = GateRun(tuple(results), elapsed, peak_mib, reused,
                  isinstance(selection, (AffectedSelection, SelectedModules)), tuple(executions), time_limit_report,
                  coverage=coverage)
    record(0 if run.passed else 1, aborted=False)
    ending_load = one_minute_load()
    maximum_load = max(maximum_load, ending_load)
    for suite in suites:
        if reused:
            print(f"{suite}: OK reused", flush=True)
            continue
        if suite not in suite_started:
            print(f"{suite}: skipped (not affected)", flush=True)
            continue
        suite_results = [result for result in results
                         if result.kind is GateJobKind.TEST_MODULE and result.suite == suite]
        failed = [module for module in suite_results if module.returncode]
        print(f"{suite}: {'RED' if failed else 'OK'} {suite_finished[suite] - suite_started[suite]:.2f}s", flush=True)
        for module in suite_results:
            key = (suite, module.module)
            if key in first_runs:
                first = first_runs[key]
                label = "passed on rerun alone; first run" if module.returncode == 0 else "first run"
                print(f"--- {suite}/{module.module} {label} exit={first.returncode} ---\n{first.output}", flush=True)
            if module.returncode:
                label = "rerun alone " if key in first_runs else ""
                print(f"--- {suite}/{module.module} {label}exit={module.returncode} ---\n{module.output}", flush=True)
    for result in results:
        if result.kind is GateJobKind.TYPE_CHECK:
            print(f"basedpyright: {'RED' if result.returncode else 'OK'}\n{result.output}", flush=True)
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
    if run.passed and not reused and ledger is not None and not isinstance(selection, SelectedModules):
        ledger.record_pass(selection)
        if isinstance(required, FullSuite):
            (gate_state_dir() / "full-required").unlink(missing_ok=True)
    return run


def promotion_edit_conflict(repo: Path, target: str, waiting: str = "") -> str:
    """Name local edits on paths that the promotion changes.

    Files that the pathspec `waiting` names hold waiting rows; the move keeps them.
    """
    environment = dict(os.environ)
    _ = environment.pop("GIT_INDEX_FILE", None)
    environment["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*arguments: str, index: str = "") -> bytes:
        return subprocess.run(["git", *arguments], cwd=repo,
                              env={**environment, **({"GIT_INDEX_FILE": index} if index else {})},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout

    try:
        staged = git("diff", "--cached", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", "--")
        # A fresh index exposes edits hidden by the live index flags.
        with tempfile.TemporaryDirectory(prefix="promotion-index-") as temporary:
            index = str(Path(temporary) / "index")
            _ = git("read-tree", "HEAD", index=index)
            files = git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", "--", index=index)
        promoted = git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", target, "--")
        kept: set[bytes] = set(git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "HEAD", "--",
                                   waiting).split(b"\0")) if waiting else set()
        conflicts = sorted(set((staged + files).split(b"\0")) & set(promoted.split(b"\0")) - kept - {b""})
        if conflicts:
            return "promotion refused: tracked edits overlap promotion: " + "; ".join(
                json.dumps(os.fsdecode(path)) for path in conflicts)
    except (OSError, subprocess.SubprocessError) as error:
        return "promotion refused: tracked edit check failed: " + str(error)
    return ""


def live_state_refusal(repo: Path, target: str) -> str:
    """Run the target tree's live state checks before its code is installed."""
    with tempfile.TemporaryDirectory(prefix="promotion-state-") as temporary:
        tree = Path(temporary)
        try:
            archive = subprocess.run(["git", "archive", "--format=tar", target], cwd=repo, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, check=True).stdout
            _ = subprocess.run(["tar", "-x", "-C", str(tree)], input=archive, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            return f"promotion refused: live state check could not export {target}: {error}"
        settings = tree / "config" / "gate.conf"
        # Chunk 6 removes the old config path.
        if not settings.exists():
            settings = tree / "config" / "merge_gate.conf"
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


# Send the same function to a Mac without repository Python modules.
PROMOTION_TRACKED_CHECK = ("import json, os, subprocess, sys, tempfile\nfrom pathlib import Path\n"
                           + inspect.getsource(promotion_edit_conflict)
                           + "reason = promotion_edit_conflict(Path.cwd(), *sys.argv[1:3])\n"
                           + "if reason: print(reason)\nraise SystemExit(bool(reason))\n")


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
    selected = os.environ.get("GATE_PASSED_DIR")
    directory = land_runs.default_state_dir() if selected is None else Path(selected).expanduser()
    identity = json.dumps([str(repo.resolve()), operation, source]).encode()
    return directory / "push-recovery" / (hashlib.sha256(identity).hexdigest() + ".json")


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


def checkpoint_retry_origin(repo: Path, origin: str, checkpoint: str) -> str:
    """Trust only this checkpoint's recorded merge, with its original parents."""
    record = read_push_record(push_record_path(repo, "checkpoint", origin + ":" + checkpoint))
    if isinstance(record, NoRecordedPush):
        return origin
    head = checked_git(repo, "rev-parse", "HEAD")
    if head != record.commit or record.source_commit != checkpoint:
        return origin
    parents = checked_git(repo, "rev-list", "--parents", "-n", "1", head).split()
    if (parents != [record.commit, record.base, checkpoint]
            or checked_git(repo, "rev-parse", origin) != record.base):
        return origin
    return record.commit


def promote(args: GateArguments, *, release_lock_wait_s: float = RELEASE_LOCK_WAIT_S,
            release_lock_poll_s: float = 0.2) -> None:
    main_repo = Path(str(args.main_repo)).expanduser().resolve()
    hold = BuildHoldWait()
    hold.wait_until_free()
    wait_for_release_lock(release_lock_wait_s, release_lock_poll_s)
    if checked_git(main_repo, "branch", "--show-current") != "main":
        raise GateRefused("promotion checkout must be on main")
    hold.wait_until_free()
    with main_push_lock.main_push_lock(main_repo):
        fetch_branches(main_repo, "main", args.merge_branch)
        head = checked_git(main_repo, "rev-parse", "HEAD")
        origin = checked_git(main_repo, "rev-parse", "origin/main")
        path = push_record_path(main_repo, "promotion", args.merge_branch)
        target = checked_git(main_repo, "rev-parse", f"origin/{args.merge_branch}")
        if head != origin:
            record = read_push_record(path)
            if (not isinstance(record, RecordedPush) or head != record.commit
                    or record.source_commit != record.commit
                    or git(main_repo, "merge-base", "--is-ancestor", origin, head).returncode
                    or git(main_repo, "merge-base", "--is-ancestor", head, target).returncode):
                raise GateRefused("main HEAD differs from origin/main")
            target = record.commit
        if git(main_repo, "merge-base", "--is-ancestor", "origin/main", f"origin/{args.merge_branch}").returncode:
            raise GateRefused("main is not an ancestor of the merge branch")
        if conflict := promotion_edit_conflict(main_repo, target, waiting_rows.WAITING_PATHS):
            raise GateRefused(conflict)
        if refusal := live_state_refusal(main_repo, target):
            raise GateRefused(refusal)
        write_push_record(path, RecordedPush(origin, target, target))
        try:
            waiting_rows.move_to(main_repo, target)
        except (OSError, UnicodeError) as error:
            raise GateRefused(f"promotion refused: {' '.join(str(error).split())}") from error
        try:
            landed = land_main.land(main_repo, target)
        except land_main.LandError as error:
            raise GateRefused(str(error)) from error
        print(land_main.hook_report(landed.hook), flush=True)
        promoted = checked_git(main_repo, "rev-parse", "HEAD")
    # Retain shell expansion of ~, while quoting arbitrary non-home paths.
    mac_repo = str(args.mac_repo)
    remote_path = '"$HOME"/' + shlex.quote(mac_repo[2:]) if mac_repo.startswith("~/") else shlex.quote(mac_repo)
    check = "python3 -c " + shlex.quote(PROMOTION_TRACKED_CHECK) + " origin/main"
    waiting = shlex.quote(waiting_rows.WAITING_PATHS)
    remote = (f"(cd {remote_path} && "
              "git fetch -q origin +refs/heads/main:refs/remotes/origin/main && "
              "if [ -f scripts/lib/waiting_rows.py ]; "
              f"then {check} {waiting} && scripts/lib/py scripts/lib/waiting_rows.py fast-forward origin/main; "
              f"else {check} && git merge --ff-only -q origin/main; fi); rc=$?; "
              "printf 'ff_rc=%s\\n' \"$rc\"; exit 0")
    try:
        result = subprocess.run([args.ssh, args.mac_host, remote],
                                cwd=main_repo, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, check=False, timeout=25)
    except (GateRefused, KeyboardInterrupt, OSError, subprocess.SubprocessError) as error:
        raise GateRefused(f"main promoted to {promoted}; Mac fast-forward failed: {error}") from error
    print(result.stdout, end="", flush=True)
    statuses = re.findall(r"^ff_rc=(\d+)\s*$", result.stdout, re.MULTILINE)
    if result.returncode or statuses != ["0"]:
        detail = "; ".join(result.stdout.splitlines() + result.stderr.splitlines())
        raise GateRefused(f"main promoted to {promoted}; Mac fast-forward failed: ssh exit={result.returncode}, ff_rc={statuses}; {detail}; the claude-sync job on the Mac retries within 15 minutes")


def rollback_merge(repo: Path, baseline: str) -> None:
    if git(repo, "rev-parse", "--verify", "MERGE_HEAD").returncode == 0:
        _ = git(repo, "merge", "--abort")
    merged = checked_git(repo, "rev-parse", "HEAD")
    result = git(repo, "reset", "--keep", baseline)
    if result.returncode == 0:
        return
    # The checkout started clean. Tracked edits created during the gate belong
    # to this run; restore them to the merge tree before retrying once.
    changed = checked_git(repo, "diff", "HEAD", "--name-only", "-z").split("\0")
    tracked = [path for path in changed if path]
    if tracked:
        _ = git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked)
    result = git(repo, "reset", "--keep", baseline)
    if result.returncode:
        blocking = git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip()
        raise GateRefused(f"merge NOT undone; merge commit {merged}; blocking files: {blocking or result.stderr.strip()}; {result.stderr.strip()}")


def notify_style(repo: Path, branch: str, tip: str) -> None:
    try:
        script = (os.environ.get("GATE_STYLE_SYNC") or shutil.which("style_sync.py")
                  or str(Path(__file__).resolve().parents[1] / "style/style_sync.py"))
        python = str(Path(__file__).resolve().parents[1] / "lib/py")
        _ = sys.stdout.flush()
        result = subprocess.run(
            [python, script, "notify", "--repo-dir", str(repo), "--branch", branch, "--tip", tip],
            capture_output=True, text=True, check=False, timeout=30,
        )
        if result.returncode or result.stdout.strip() or result.stderr.strip():
            detail = failure_detail(result)
            print("style sync: " + detail.replace("\n", "; "), flush=True)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("style sync: " + str(error).replace("\n", "; "), flush=True)


# add_unit.commit_paths commits a production doc change on the merge branch and leaves its push to
# this gate (user, 2026-10-08: a push of its own starts CI). Its subjects start with this.
DOC_COMMIT_HEAD = "production("


def check_local_doc_commits(repo: Path, origin: str) -> None:
    """The merge HEAD is origin's merge branch plus only production doc commits, which go out with the merge."""
    if git(repo, "merge-base", "--is-ancestor", origin, "HEAD").returncode:
        raise GateRefused("merge HEAD differs from origin merge branch")
    ahead = checked_git(repo, "log", "--format=%H %P%x09%s", f"{origin}..HEAD")
    for line in ahead.splitlines():
        hashes, _, subject = line.partition("\t")
        if len(hashes.split()) != 2 or not subject.startswith(DOC_COMMIT_HEAD):
            raise GateRefused(f"merge HEAD differs from origin merge branch: {hashes.split()[0][:12]} {subject}")
        print(f"Local doc commit goes out with this merge: {hashes.split()[0][:12]} {subject}", flush=True)


@gate_failure_boundary()
def merge_checkpoint(args: GateArguments) -> int:
    hold = BuildHoldWait()
    hold.wait_until_free()
    repo = Path(str(args.repo)).resolve()
    # Untracked files (each showrunner's LOG) never block; a merge that would
    # overwrite one fails on its own and is aborted.
    if checked_git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise GateRefused("merge checkout has uncommitted tracked changes")
    if checked_git(repo, "branch", "--show-current") != args.merge_branch:
        raise GateRefused("checkout is not on the merge branch")
    fetch_branches(repo, args.merge_branch, args.unit_branch)
    baseline = checked_git(repo, "rev-parse", "HEAD")
    checkpoint = checked_git(repo, "rev-parse", "--verify", "--end-of-options", f"{args.checkpoint}^{{commit}}")
    origin = f"origin/{args.merge_branch}"
    check_local_doc_commits(repo, checkpoint_retry_origin(repo, origin, checkpoint))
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
        raise GateRefused(f"checkpoint commits without a {change_review.TRAILER} line: "
                          + "; ".join(refused) + "; " + change_review.HELD_NEXT_STEP)
    producer = change_review.unit_producer(args.unit)
    if review_list is not None:
        try:
            _ = change_review.publication_changes(commits, production, known_producer=producer)
        except (change_review.ChangeReviewError, OSError) as error:
            raise GateRefused(f"{error}: the staff record is read before the merge") from error
    subject = f"Merge {args.unit} {args.phase} ({args.checkpoint}) into {args.merge_branch}"
    recovery = ACTIVE_GATE_RECOVERY.get()
    if isinstance(recovery, GateRecovery):
        recovery.rollback = baseline
        recovery.rollback_head = baseline
        recovery.rollback_source = checkpoint
        recovery.save()
    try:
        hold.wait_until_free()
        result = git(repo, "merge", "--no-ff", "-m", f"{subject}\n\n{args.body}", checkpoint)
        if result.returncode:
            conflicts = git(repo, "diff", "--name-only", "--diff-filter=U").stdout.strip()
            abort = git(repo, "merge", "--abort")
            raise GateRefused(f"merge failed; conflicts: {conflicts or '(none)'}; {result.stderr.strip()}"
                              + (f"; abort failed: {abort.stderr.strip()}" if abort.returncode else ""))
        merged = checked_git(repo, "rev-parse", "HEAD")
        if isinstance(recovery, GateRecovery):
            recovery.rollback_head = merged
            recovery.save()
        if isinstance(producer, str):
            change_review.record_merge_producer(change_review.KnownMergeProducer(merged, producer))
        if merged != baseline:
            write_push_record(push_record_path(repo, "checkpoint", origin + ":" + checkpoint),
                              RecordedPush(baseline, merged, checkpoint))
        previous_unit = os.environ.get(admission_records.BUILDLOG_UNIT)
        os.environ[admission_records.BUILDLOG_UNIT] = args.unit
        try:
            suites = run_gate_suites(repo, module_time_limit_s=float(args.module_time_limit_s),
                                     source="checkpoint", full=args.full, gate_job=args.gate_job)
        finally:
            if previous_unit is None:
                _ = os.environ.pop(admission_records.BUILDLOG_UNIT, None)
            else:
                os.environ[admission_records.BUILDLOG_UNIT] = previous_unit
        if not suites.passed:
            if suites.time_limit_report:
                tell_time_limit(args.unit, repo, suites)
            raise GateRefused("RED: " + (suites.time_limit_report or "types or suites failed"))
        fetch_branches(repo, "main")
        if git(repo, "merge-base", "--is-ancestor", "origin/main", "HEAD").returncode:
            raise GateRefused("origin/main is not an ancestor of the merge branch")
        hold.wait_until_free()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as error:
        if isinstance(recovery, GateRecovery) and recovery.has_unresolved_jobs():
            raise
        rollback_merge(repo, baseline)
        if isinstance(recovery, GateRecovery):
            recovery.rollback = ""
            recovery.save()
        raise GateRefused(f"{error or type(error).__name__}; merge undone, not pushed") from error
    if isinstance(recovery, GateRecovery):
        recovery.rollback = ""
        recovery.save()
    _ = checked_git(repo, "push", "origin", str(args.merge_branch))
    notify_style(repo, str(args.merge_branch), checked_git(repo, "rev-parse", "HEAD"))
    print(f"Pushed {args.merge_branch}: {checked_git(repo, 'rev-parse', '--short', 'HEAD')}", flush=True)
    if args.promote:
        promote(args)
    if review_list is not None:
        record_changes(repo, review_list, production, str(args.merge_branch),
                       known_producer=change_review.KnownMergeProducer(merged, producer)
                       if isinstance(producer, str) else producer)
    return 0


def change_review_list(args: GateArguments) -> tuple[Path, Path | None]:
    """The production whose merge this is, and the list its rows go to: --change-review, else its own.

    The production is --production, else the calling showrunner's. Rows always name their
    production, so --change-review needs --production too.
    """
    if args.change_review and not args.production:
        raise GateRefused("--change-review needs --production: every row's list names its production")
    try:
        production = change_review.production_doc(str(args.production))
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
                   known_producer: change_review.KnownMergeProducer | change_review.UnknownProducer = change_review.UNKNOWN_PRODUCER) -> None:
    """Scan published merges after every promotion step succeeds."""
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
    owner = nightly_owner(args)
    row = staff.snapshot().by_id(staff.StaffId(owner))
    return row.name if row is not None else owner


def type_check_summaries(output: str) -> list[str]:
    return [line for line in output.splitlines()
            if re.fullmatch(r"\d+ errors?, \d+ warnings?, \d+ notes?", line)]


def nightly_check_values(result: GateRun) -> dict[str, str]:
    types = [job for job in result.jobs if job.kind is GateJobKind.TYPE_CHECK]
    failed_types = [job for job in types if job.returncode]
    summaries = type_check_summaries("\n".join(job.output for job in failed_types))
    failed = [f"{job.suite}/{job.module}" for job in result.jobs
              if job.kind is GateJobKind.TEST_MODULE and job.returncode]
    config = conf.read("gate")
    limit = config.whole("nightly_result_modules") if failed and config.text("nightly_result_push") != "off" else len(failed)
    unfinished = (any(job.kind is GateJobKind.RUNNER_FAILURE for job in result.jobs)
                  or not result.jobs and not result.passed)
    return {
        "types": ("did not run" if not types else "passed" if not failed_types
                  else "failed with " + summaries[-1] if summaries else "failed"),
        "tests": ("did not finish" if unfinished else "failed in " + ", ".join(failed[:limit])
                  + (f" and {len(failed) - limit} more" if len(failed) > limit else "")
                  if failed else "passed"),
        "outcome": "passed" if result.passed else "failed",
    }


def push_nightly_result(args: GateArguments, result: GateRun | Exception) -> None:
    try:
        from scripts.message import send_budget
        from scripts.notify import push_texts, review
        from scripts.notify.pushover import MESSAGE_MAX
        config = conf.read("gate")
        if config.text("nightly_result_push") == "off":
            return
        values = {"branch": args.merge_branch, "time": datetime.now(user_zone()).strftime("%H:%M %Z")}
        if isinstance(result, Exception):
            values["action"] = "None. The next nightly run tries again."
            values["reason"] = ""
            empty = push_texts.render("nightly.not_run", **values)
            reason = " ".join(str(result).split()).rstrip(".") or type(result).__name__
            values["reason"] = reason[:max(0, MESSAGE_MAX - len(empty.message))].rstrip(".")
            rendered = push_texts.render("nightly.not_run", **values)
        else:
            values.update(nightly_check_values(result))
            rendered = push_texts.render("nightly.result", **values)
        sent = subprocess.run(push_texts.user_send_argv(rendered, key="nightly-result"),
                              capture_output=True, text=True, check=False,
                              timeout=send_budget.user_seconds(review.user_send_seconds()))
        if sent.returncode:
            raise ValueError(failure_detail(sent))
        print("Nightly result push: " + next(iter(sent.stdout.splitlines()), ""), flush=True)
    except Exception as error:
        print("Nightly result push could not be sent: " + " ".join(str(error).split()), flush=True)


@dataclass(frozen=True)
class NightlyNoticeUnreceived:
    """sdlc has no confirmed delivery of this result."""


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
class NightlyPushPending:
    """Assignment must release the result push."""


@dataclass(frozen=True)
class NightlyPushAccepted:
    at: str


@dataclass(frozen=True)
class NightlyRedResult:
    id: str
    branch: str
    tree: str
    finished: str
    failures: tuple[str, ...]
    types: str
    tests: str
    received: NightlyNoticeUnreceived | NightlyNoticeReceived = NightlyNoticeUnreceived()
    assignment: NightlyFixUnassigned | NightlyFixAssigned = NightlyFixUnassigned()
    delivery: NightlyPushPending | NightlyPushAccepted = NightlyPushPending()
    alerted: NightlyAlertUnsent | NightlyAlertSent = NightlyAlertUnsent()


@contextmanager
def nightly_red_lock(*, wait: bool = False) -> Generator[Path]:
    directory = gate_state_dir() / "nightly-red"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise GateRefused("another nightly result operation is running; retry") from error
        yield directory


def save_nightly_red(directory: Path, result: NightlyRedResult) -> None:
    write_text_atomic(directory / f"{result.id}.json", json.dumps(asdict(result)) + "\n")


def read_nightly_red(path: Path) -> NightlyRedResult:
    def fields(value: object) -> dict[str, object]:
        if not isinstance(value, dict):
            raise GateRefused(f"{path}: expected a nightly result table")
        return cast(dict[str, object], value)

    def text(values: dict[str, object], key: str) -> str:
        value = values.get(key)
        if not isinstance(value, str) or not value:
            raise GateRefused(f"{path}: missing nightly result {key}")
        return value

    def at(values: dict[str, object], key: str) -> str:
        value = text(values, key)
        if datetime.fromisoformat(value).tzinfo is None:
            raise GateRefused(f"{path}: nightly time has no time zone")
        return value

    saved = fields(cast(object, json.loads(path.read_text())))
    failures = saved.get("failures")
    if not isinstance(failures, list) or not all(isinstance(line, str) for line in cast(list[object], failures)):
        raise GateRefused(f"{path}: expected nightly failure lines")
    identity = text(saved, "id")
    if identity != path.stem or not re.fullmatch(r"[a-zA-Z0-9_-]+", identity):
        raise GateRefused(f"{path}: nightly result identity differs")
    received, assignment, delivery = (fields(saved.get(key)) for key in ("received", "assignment", "delivery"))
    # A result saved before the owner alert existed has no alert table.
    alerted = fields(saved.get("alerted", {}))
    return NightlyRedResult(identity, text(saved, "branch"), text(saved, "tree"), at(saved, "finished"),
        tuple(cast(list[str], failures)), text(saved, "types"), text(saved, "tests"),
        NightlyNoticeReceived(at(received, "at")) if received else NightlyNoticeUnreceived(),
        NightlyFixAssigned(text(assignment, "unit"), at(assignment, "at")) if assignment else NightlyFixUnassigned(),
        NightlyPushAccepted(at(delivery, "at")) if delivery else NightlyPushPending(),
        NightlyAlertSent(at(alerted, "at")) if alerted else NightlyAlertUnsent())


def nightly_time(at: str) -> str:
    return datetime.fromisoformat(at).astimezone(user_zone()).strftime("%H:%M %Z")


def send_nightly_red(directory: Path, result: NightlyRedResult, assignment: NightlyFixAssigned) -> bool:
    from scripts.message import send_budget
    from scripts.notify import push_texts, review

    if isinstance(result.delivery, NightlyPushAccepted) or conf.read("gate").text("nightly_result_push") == "off":
        return False
    values = dict(branch=result.branch, time=nightly_time(result.finished),
                  types=result.types, tests=result.tests, outcome="failed")
    if isinstance(result.received, NightlyNoticeReceived):
        row = staff.snapshot().by_id(staff.StaffId(assignment.unit))
        rendered = push_texts.render("nightly.assigned", **values, unit=row.name if row is not None else assignment.unit,
                                    assigned=nightly_time(assignment.at), received=nightly_time(result.received.at))
    else:
        rendered = push_texts.render("nightly.result", **values)
    command = push_texts.user_send_argv(rendered, key=f"nightly-result:{result.id}")
    # This window exceeds the complete datetime range. Accepted results never expire.
    command.extend(["--repeat-minutes", str(timedelta.max.days * 1440)])
    sent = subprocess.run(command, capture_output=True, text=True, check=False,
                          timeout=send_budget.user_seconds(review.user_send_seconds()))
    if sent.returncode:
        raise GateRefused("Nightly result push could not be sent: " + failure_detail(sent))
    save_nightly_red(directory, replace(result, delivery=NightlyPushAccepted(datetime.now(UTC).isoformat())))
    print("Nightly result push: " + next(iter(sent.stdout.splitlines()), ""), flush=True)
    return True


def assign_nightly_red(unit: str, identity: str = "") -> int:
    record = staff.snapshot()
    row = record.by_member_reference(unit) or record.by_path(unit if "/" in unit else f"sdlc/{unit}")
    if row is None or row.kind != "unit" or record.parent_of(row) is None:
        raise GateRefused(f"{unit}: choose a unit director by staff ID or <production>/<unit> path")
    with nightly_red_lock() as directory:
        results = [read_nightly_red(path) for path in sorted(directory.glob("*.json"))]
        if identity:
            results = [result for result in results if result.id == identity]
        else:
            pending = [result for result in results if isinstance(result.delivery, NightlyPushPending)]
            results = pending or sorted(results, key=lambda result: result.finished)[-1:]
        if len(results) != 1:
            raise GateRefused("choose one saved red result with --result ID")
        result = results[0]
        assignment = result.assignment
        if isinstance(assignment, NightlyFixAssigned) and assignment.unit != str(row.id):
            raise GateRefused(f"{result.id}: another unit already owns this fix")
        changed = isinstance(assignment, NightlyFixUnassigned)
        if isinstance(assignment, NightlyFixUnassigned):
            assignment = NightlyFixAssigned(str(row.id), datetime.now(UTC).isoformat())
            result = replace(result, assignment=assignment,
                             received=result.received if isinstance(result.received, NightlyNoticeReceived)
                             else NightlyNoticeReceived(assignment.at))
            save_nightly_red(directory, result)
        changed = send_nightly_red(directory, result, assignment) or changed
        print("done" if changed else "unchanged")
    return 0


def alert_nightly_unassigned(directory: Path, result: NightlyRedResult) -> bool:
    """Tell the production owner once in each assignment window that a red result has no assigned fix."""

    window = timedelta(minutes=conf.read("gate").whole("nightly_assign_minutes"))
    now = datetime.now(UTC)
    since = datetime.fromisoformat(result.alerted.at if isinstance(result.alerted, NightlyAlertSent) else result.finished)
    if now - since < window:
        return False
    owner = nightly_owner_name(GateArguments(merge_branch=result.branch))
    minutes = int((now - datetime.fromisoformat(result.finished)).total_seconds() // 60)
    outcome = showrunners.tell(owner, f"merge-gate-nightly-unassigned:{result.id}",
        f"Nightly merge gate result {result.id} has no assigned fix after {minutes} minutes: "
        + f"{result.branch} tree {result.tree}. Type check: {result.types}. Full tests: {result.tests}. "
        + f"The user gets the result push only after assignment: gate.py nightly-assigned --result {result.id} --unit UNIT.")
    print(f"Nightly assignment alert: {outcome}", flush=True)
    if outcome != f"told {owner}":
        return False
    save_nightly_red(directory, replace(result, alerted=NightlyAlertSent(now.isoformat())))
    return True


def check_nightly_assignments() -> int:
    if not (gate_state_dir() / "nightly-red").is_dir():
        print("unchanged")
        return 0
    changed = False
    failed = False
    with nightly_red_lock() as directory:
        for path in sorted(directory.glob("*.json")):
            try:
                result = read_nightly_red(path)
                if isinstance(result.assignment, NightlyFixUnassigned):
                    changed = alert_nightly_unassigned(directory, result) or changed
                elif isinstance(result.delivery, NightlyPushPending):
                    changed = send_nightly_red(directory, result, result.assignment) or changed
            except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Nightly result check: {error}", file=sys.stderr)
                failed = True
    print("done" if changed else "unchanged")
    return int(failed)


@dataclass(frozen=True)
class NightlyMergeReceipt:
    checkpoint: str
    merge: str
    at: float
    issue: str


@dataclass(frozen=True)
class NoNightlyAuthor:
    """The blamed commit has no identified author unit."""


@dataclass(frozen=True)
class NightlyTypeNotices:
    details: tuple[str, ...] = ()
    assignment: NightlyFixAssigned | NightlyFixUnassigned = NightlyFixUnassigned()


def _nightly_merge_receipts() -> list[NightlyMergeReceipt]:
    path = unit_runs.history_root() / "merge_receipts.jsonl"
    receipts: list[NightlyMergeReceipt] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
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


def _nightly_diagnostic_line(line: str) -> str:
    encoded = line.encode()
    if len(encoded) <= NIGHTLY_TYPE_LINE_BYTES:
        return line
    return encoded[:NIGHTLY_TYPE_LINE_BYTES - 3].decode(errors="ignore") + "..."


def _nightly_type_recheck(diagnostics: Sequence[NightlyUnitDiagnostic]) -> str:
    files = sorted({item.path.as_posix() for item in diagnostics})
    arguments = shlex.join("./" + path if path.startswith("-") else path for path in files)
    listed = _nightly_diagnostic_line(arguments)
    if listed != arguments:
        return f"Files include {listed} Run `basedpyright scripts` to see every diagnostic."
    return f"Run `basedpyright {listed}` to see every diagnostic in these files."


def _nightly_diagnostic_excerpt(lines: Sequence[str]) -> str:
    shown = "\n".join(_nightly_diagnostic_line(line) for line in lines[:NIGHTLY_TYPE_DIAGNOSTIC_LINES])
    omitted = len(lines) - NIGHTLY_TYPE_DIAGNOSTIC_LINES
    return f"{shown}\n{omitted} other diagnostic lines omitted." if omitted > 0 else shown


def _notify_nightly_type_authors(repo: Path, tip: str, result_id: str, type_failures: Sequence[GateJobResult],
                                 tests_passed: bool, production: staff.StaffId) -> NightlyTypeNotices:
    pattern = re.compile(r"\s*(.+):([1-9]\d*):\d+ - (?:error|warning|information|note):.*")
    diagnostics = [[(line.strip(), match[1], match[2]) for line in job.output.splitlines()
                    if (match := pattern.fullmatch(line))] for job in type_failures]
    if not any(diagnostics):
        return NightlyTypeNotices()
    try:
        members = staff.snapshot()
    except (OSError, ValueError) as error:
        return NightlyTypeNotices((f"Could not read staff for type diagnostics. {error}",))
    receipts = _nightly_merge_receipts()
    authors: dict[str, staff.StaffRow | NoNightlyAuthor] = {}
    by_unit: dict[staff.StaffId, tuple[staff.StaffRow, list[NightlyUnitDiagnostic]]] = {}
    complete = all(diagnostics)
    for lines in diagnostics:
        for line, filename, number in lines:
            try:
                path = Path(filename)
                if path.is_absolute():
                    path = path.relative_to(repo)
                blame = checked_git(repo, "blame", "--porcelain", "-L", f"{number},{number}", tip, "--", str(path))
                blamed = blame.split(" ", 1)[0]
                if blamed not in authors:
                    authors[blamed] = _nightly_author(repo, tip, blamed, receipts, members, production)
                author = authors[blamed]
            except (GateRefused, OSError, ValueError, KeyError, subprocess.SubprocessError):
                complete = False
                continue
            if isinstance(author, NoNightlyAuthor):
                complete = False
                continue
            by_unit.setdefault(author.id, (author, []))[1].append(NightlyUnitDiagnostic(line, path))
    details: list[str] = []
    for author, items in by_unit.values():
        lines = [item.text for item in items]
        diagnostics_text = _nightly_diagnostic_excerpt(lines)
        try:
            notice = showrunners.send_to_address(f"session:{author.current_session}",
                f"gate-nightly:{result_id}:{author.id}",
                "The nightly type check is red on your change. Fix it in your next phase.\n"
                + diagnostics_text + "\n" + _nightly_type_recheck(items),
                recipient=author.name, sender="gate")
            delivered = not notice.failed
        except (OSError, ValueError, subprocess.SubprocessError):
            delivered = False
        complete = complete and delivered
        heading = f"Sent to {author.name}" if delivered else f"Could not send to {author.name}"
        details.extend([f"{heading}:", *lines])
    if tests_passed and complete and by_unit:
        first = max(by_unit.values(), key=lambda entry: len(entry[1]))[0]
        return NightlyTypeNotices(tuple(details), NightlyFixAssigned(first.id, datetime.now(UTC).isoformat()))
    return NightlyTypeNotices(tuple(details))


def tell_nightly_red(args: GateArguments, tree: str, failed: Sequence[str], *,
                     type_failures: Sequence[GateJobResult] = (), result_id: str = "",
                     author_notices: Sequence[str] = ()) -> NightlyNoticeReceived | NightlyNoticeUnreceived:
    requires_full = bool(failed) or not type_failures
    try:
        detail = (f"Failed modules: {', '.join(failed) or '(runner failure)'}. "
                  + "Every merge gate now requires the full suite until a merge gate passes."
                  if requires_full else "Tests passed. A type failure does not require full test runs.")
        if type_failures:
            lines = [line for job in type_failures for line in job.output.splitlines()]
            summaries = type_check_summaries("\n".join(lines))
            diagnostics = [line for line in lines if line not in summaries]
            detail += "\nType check failed:\n" + "\n".join(
                _nightly_diagnostic_line(line) for line in diagnostics[:NIGHTLY_TYPE_DIAGNOSTIC_LINES])
            detail += f"\n{max(0, len(diagnostics) - NIGHTLY_TYPE_DIAGNOSTIC_LINES)} other diagnostic lines omitted."
            if summaries:
                detail += "\n" + summaries[-1]
        if author_notices:
            detail += "\n" + _nightly_diagnostic_excerpt(author_notices)
        if result_id:
            detail += f"\nAssign the fix, then run gate.py nightly-assigned --result {result_id} --unit UNIT."
        owner = nightly_owner_name(args)
        outcome = showrunners.tell(owner, f"merge-gate-nightly:{tree}",
                                   f"Nightly merge gate is red: {args.merge_branch} tree {tree}. " + detail)
        print(f"Nightly notice: {outcome}", flush=True)
        if outcome == f"told {owner}":
            return NightlyNoticeReceived(datetime.now(UTC).isoformat())
    except (GateRefused, change_review.ChangeReviewError, OSError, ValueError) as error:
        marker_note = "; full-required marker kept" if requires_full else ""
        print(f"Nightly notice could not be sent: {error}{marker_note}", flush=True)
    return NightlyNoticeUnreceived()


def nightly_git(repo: Path, *arguments: str) -> str:
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
                   "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh") + " -oBatchMode=yes"}
    result = subprocess.run(["git", "-C", str(repo), *arguments], env=environment, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=300, check=False)
    if result.returncode:
        raise GateRefused(f"nightly git {' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout.strip()


def _nightly_unit(args: GateArguments) -> str:
    """Use the production's merge unit or the nightly role."""
    if args.unit:
        return copies.checked_owner(args.unit)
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
    return copies.checked_owner(str(units[0].id))


def nightly(args: GateArguments) -> int:
    unit = _nightly_unit(args)
    run: GateRun | NightlyRunState = NightlyRunState.NOT_STARTED
    result_sent = False
    try:
        repo = Path(args.repo).expanduser().resolve()
        _ = nightly_git(repo, "check-ref-format", f"refs/heads/{args.merge_branch}")
        _ = nightly_git(repo, "fetch", "origin",
                        f"+refs/heads/{args.merge_branch}:refs/remotes/origin/{args.merge_branch}")
        commit = checked_git(repo, "rev-parse", f"refs/remotes/origin/{args.merge_branch}")
        owner = nightly_owner(args)
        with copies.standing(unit, repo, copies.CommittedSource(commit), step="test-nightly") as clone:
            tree = checked_git(clone, "rev-parse", "HEAD^{tree}")
            try:
                run = run_suites(clone, NIGHTLY_TYPE_DIRS,
                                 module_time_limit_s=args.module_time_limit_s, full=True)
            except (GateRefused, OSError, subprocess.SubprocessError) as error:
                print(f"Nightly suite runner failed: {error}", flush=True)
                run = GateRun((GateJobResult("runner", "suite-run", 1, 0, str(error),
                                            kind=GateJobKind.RUNNER_FAILURE),), 0, 0)
            marker = gate_state_dir() / "full-required"
            if run.passed:
                marker.unlink(missing_ok=True)
                result_sent = True
                push_nightly_result(args, run)
                return 0
            type_failures = [job for job in run.jobs if job.returncode and job.kind is GateJobKind.TYPE_CHECK]
            failed = [f"{job.suite}/{job.module}" for job in run.jobs
                      if job.returncode and job.kind is not GateJobKind.TYPE_CHECK]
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
            result_sent = True
            at = datetime.now(UTC).isoformat()
            identity = hashlib.sha256(f"{args.merge_branch}\n{tree}\n{at}".encode()).hexdigest()[:24]
            values = nightly_check_values(run)
            failures = tuple(line for job in run.jobs if job.returncode
                             for line in (f"{job.suite}/{job.module}", *job.output.splitlines()))
            result = NightlyRedResult(identity, args.merge_branch, tree, at, failures, values["types"], values["tests"])
            with nightly_red_lock(wait=True) as directory:
                save_nightly_red(directory, result)
                notices = _notify_nightly_type_authors(clone, commit, identity, type_failures,
                                                       not failed and not run.time_limit_report, staff.StaffId(owner))
                assignment = notices.assignment
                received = tell_nightly_red(args, tree, [*failed, run.time_limit_report] if run.time_limit_report else failed,
                                            type_failures=type_failures, author_notices=notices.details,
                                            result_id=identity if isinstance(assignment, NightlyFixUnassigned) else "")
                result = replace(result, received=received, assignment=assignment)
                save_nightly_red(directory, result)
                if isinstance(assignment, NightlyFixAssigned):
                    _ = send_nightly_red(directory, result, assignment)
                else:
                    print(f"Assign the fix: gate.py nightly-assigned --result {identity} --unit UNIT", flush=True)
            return 1
    except (Exception, KeyboardInterrupt) as error:
        if not result_sent and not (isinstance(run, GateRun) and not run.passed):
            reason = GateRefused("interrupted by SIGINT") if isinstance(error, KeyboardInterrupt) else error
            push_nightly_result(args, run if isinstance(run, GateRun) else reason)
        raise


def add_suite_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--repo", "--checkout", default=str(Path.cwd()))
    _ = parser.add_argument("--module-time-limit-s", type=float, default=DEFAULT_MODULE_TIME_LIMIT_S,
                            help="kill a module still running after this many seconds (default: 1800); slowest measured: 387 s at load 152")
    _ = parser.add_argument("--full", action="store_true", help="run all test modules even with a certified base")
    _ = parser.add_argument("--module", action="append", default=[], dest="modules",
                            help="run only this module, named as the gate prints it (suite/module), with no gate record")


def combine_gate_runs(first: GateRun, second: GateRun, *, seconds: float) -> GateRun:
    reports = "\n".join(filter(None, (first.time_limit_report, second.time_limit_report)))
    return GateRun(first.jobs + second.jobs, seconds, max(first.peak_memory_mib, second.peak_memory_mib),
                   selection_certified=True,
                   executions=(first.executions or first.jobs) + (second.executions or second.jobs),
                   time_limit_report=reports)


@gate_failure_boundary()
def run_gate_suites(repo: Path, type_dirs: Sequence[str] = (),
                    module_time_limit_s: float = DEFAULT_MODULE_TIME_LIMIT_S, *,
                    source: Literal["tests-only", "checkpoint"] = "tests-only", full: bool = False,
                    mode: SuiteMode = SuiteMode.GATE,
                    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED) -> GateRun:
    """Route gates through AWS. Split affected tests between natedev and the Mac."""
    def run_local(types: Sequence[str]) -> GateRun:
        return run_suites(repo, types, module_time_limit_s, source=source, full=full, mode=mode)

    cloud = cast(CloudGateRoute, cast(object, import_module('scripts.aws_target.cloud_gate')))

    def run_local_subset(paths: tuple[str, ...], types: Sequence[str]) -> GateRun:
        return run_suites(repo, types, module_time_limit_s, source=source, full=full,
                          mode=mode, selected=SelectedModules(paths))

    def run_cloud(selection: AllModules | TreeSelection) -> GateRun:
        outcome = cloud.route(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                              selected=selection, gate_job=gate_job)
        if isinstance(outcome, str):
            print('Cloud gate uses natedev: ' + outcome, flush=True)
            return run_local(type_dirs)
        if not type_dirs or outcome.time_limit_report:
            return outcome
        local = run_local_subset((), type_dirs)
        return combine_gate_runs(outcome, local, seconds=outcome.seconds + local.seconds)

    absent = [name for name in type_dirs if not (repo / name).exists()]
    if absent:
        raise GateRefused(f"type dirs not found under {repo}: {', '.join(absent)}")
    if mode is SuiteMode.GATE:
        return run_cloud(ALL_MODULES)

    selected: AllModules | TreeSelection = ALL_MODULES
    whole_suite = full
    if not full:
        try:
            tree, dirty = cloud.working_tree(repo)
        except affected_modules.GraphError as error:
            raise GateRefused(str(error)) from error
        tested_tree = (UnrecordableTestTree("checkout is dirty", tuple(sorted(dirty))) if dirty
                       else CleanTestTree(tree, checked_git(repo, "rev-parse", "HEAD")))
        modules = discover_test_modules(repo)
        selection, ledger = select_targeted_modules(repo, tested_tree, modules, source=source)
        if ledger.reuse(report=False):
            return run_local(type_dirs)
        whole_suite = isinstance(selection, FullSuite)
        paths = selection.modules if isinstance(selection, AffectedSelection) else tuple(path for _, path in modules)
        selected = TreeSelection(tuple(str(path.relative_to(repo)) for path in paths), tree)
        if isinstance(selection, AffectedSelection) and not selection.modules:
            if type_dirs:
                return run_local(type_dirs)
            ledger.record_pass(selection)
            record_gate_run(ledger, (), (), {}, {}, started_at=time.time(), wall_s=0.0,
                            hold_wait_s=0.0, selection=selection, reused=False, reason="", status=0,
                            max_jobs=0, peak_mib=0.0, cap_mib=0.0, aborted=False, mode=mode)
            return GateRun((), 0.0, 0.0, selection_certified=True)

    mac_module = mac_gate_process.MAC_GATE_MODULE
    try:
        mac = mac_gate_process.load_mac_gate_route(mac_module)
    except ModuleNotFoundError as error:
        if error.name != mac_module:
            raise
        return run_cloud(selected)
    try:
        exclusions = mac.read_modules(repo)
        if isinstance(exclusions, MacGateExcludeFileMissing):
            return run_cloud(selected)
        excluded = set(exclusions.paths)
        if isinstance(selected, AllModules):
            tree, _dirty = cloud.working_tree(repo)
            modules = discover_test_modules(repo)
            assignment = TreeSelection(tuple(path.relative_to(repo).as_posix() for _, path in modules), tree)
        else:
            assignment = selected
        mac_paths = tuple(path for path in assignment.paths if path not in excluded)
        linux_paths = tuple(path for path in assignment.paths if path in excluded)
        if mac_paths:
            with mac_gate_process.start_mac_gate(
                    mac_module, repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                    selected=TreeSelection(mac_paths, assignment.tree)) as mac_result:
                if linux_paths or type_dirs:
                    linux = run_local_subset(linux_paths, type_dirs)
                else:
                    linux = GateRun((), 0.0, 0.0, selection_certified=True)
                outcome = mac_result.result()

            if isinstance(outcome, mac_gate_process.MacGateMiss):
                print("Mac gate uses natedev: " + outcome.reason, flush=True)
                outcome = GateRun((), outcome.seconds, 0.0, coverage=ModuleCoverage.SUBSET)

            def module_path(job: GateJobResult) -> str:
                return f"scripts/{job.suite}/{job.module}"

            requested_paths = set(mac_paths)
            passed_jobs = tuple(job for job in outcome.jobs
                                if job.kind is GateJobKind.TEST_MODULE and job.returncode == 0
                                and not job.killed_for and not job.tripwire_tripped and module_path(job) in requested_paths)
            passed_paths = {module_path(job) for job in passed_jobs}
            mac_pass = replace(outcome, jobs=passed_jobs, time_limit_report="",
                               executions=outcome.executions or outcome.jobs)
            run = combine_gate_runs(linux, mac_pass, seconds=max(linux.seconds, mac_pass.seconds))
            missing = tuple(path for path in mac_paths if path not in passed_paths)
            if missing:
                print(f"Mac gate uses natedev for {len(missing)} modules without a pass", flush=True)
                complete_local_run = whole_suite and not linux_paths and not passed_paths
                if complete_local_run:
                    local = run_local(())
                else:
                    local = run_local_subset(missing, ())
                run = combine_gate_runs(run, local, seconds=run.seconds + local.seconds)
                if complete_local_run:
                    run = replace(run, tests_reused=local.tests_reused, coverage=local.coverage)
        elif whole_suite:
            run = run_local(type_dirs)
        else:
            run = run_local_subset(linux_paths, type_dirs)
        if cloud.working_tree(repo)[0] != assignment.tree:
            raise GateRefused("The checkout changed during the split gate")
        return run
    except affected_modules.GraphError as error:
        raise GateRefused(str(error)) from error


def tell_time_limit(owner: str, repo: Path, run: GateRun) -> None:
    """Use the failed gate owner message path for a stopped run."""
    from scripts.message import send_budget, session_send

    try:
        sent = subprocess.run(session_send.send_argv("--to", owner, "--from", "gate",
                              "--key", f"gate-time-limit:{repo}", "--text", run.time_limit_report),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              check=False, timeout=send_budget.seconds())
        if sent.returncode:
            raise ValueError(failure_detail(sent))
        print(f"Gate time limit notice: {sent.stdout.strip()}", flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Gate time limit notice could not be sent: {error}", flush=True)


def run_named_modules(repo: Path, names: Sequence[str], module_time_limit_s: float, mode: SuiteMode) -> GateRun:
    """Run only the named modules, as a merge red's check on its base.

    The run takes no admission, hold, time limit, ledger entry or gate record, so it never certifies the tree.
    """
    return run_suites(repo, [], module_time_limit_s, machine=WholeMachine(), mode=mode,
                      selected=SelectedModules(tuple(f"scripts/{name}" for name in names)),
                      time_limit=gate_record.NoGateTimeLimit("named modules"))


def report_gate_refusal(error: BaseException) -> int:
    failure = ACTIVE_GATE_FAILURE.get()
    if failure is not None and failure.cleanup_failure is not None:
        error = failure.cleanup_failure
    detail = "gate interrupted by SIGINT" if isinstance(error, KeyboardInterrupt) else str(error)
    try:
        with cancellation.defer_cleanup_signals():
            print(f"REFUSED: {detail}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        pass
    return 1


@gate_failure_boundary()
def run_tests_only(args: GateArguments, mode: SuiteMode) -> int:
    try:
        with scratch.copy_lock(Path(args.repo).expanduser().resolve()):
            repo = Path(args.repo).resolve()
            with gate_recovery(repo):
                run = (run_named_modules(repo, args.modules, args.module_time_limit_s, mode) if args.modules else
                       run_gate_suites(repo, module_time_limit_s=args.module_time_limit_s, full=args.full,
                                       mode=mode, gate_job=args.gate_job))
            if run.time_limit_report:
                tell_time_limit(copies.source_owner(repo), repo, run)
            return 0 if run.passed else 1
    except (copies.CopyError, GateRefused, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        return report_gate_refusal(error)


def _sweep_nightly_build_folders() -> None:
    """Sweep unused build folders after the nightly run."""
    for machine in ("natedev", "Mac"):
        try:
            if machine == "natedev":
                if sweep.main(["--unused-folders"]):
                    raise RuntimeError("the build folder sweep failed")
            else:
                scripts = Path(__file__).resolve().parents[1]
                _ = subprocess.run([sys.executable, str(scripts / "lib/nix_env.py"), "exec",
                                    sys.executable, str(scripts / "mac_test/mac_queue_run.py"),
                                    "--kind", "run", "--what", "Sweep unused Mac build folders", "--package", "claude",
                                    # The nightly runs from $HOME, which is not a repository; the queue refuses that as "repo".
                                    "--worktree", str(scripts.parent), "--", "/bin/zsh", "-c",
                                    '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lint/sweep.py" --unused-folders'],
                                   check=True, capture_output=True, text=True)
        except (Exception, KeyboardInterrupt) as error:
            detail = f"Nightly build folder sweep on {machine} failed: " + " ".join(str(error).splitlines())
            if isinstance(error, subprocess.CalledProcessError):
                # The queue prints its refusal on stdout and the Mac queue prints its heading on stderr.
                detail += " " + " ".join((cast(str, error.stderr or "") + cast(str, error.stdout or "")).splitlines())
            print(detail, flush=True)
            try:
                _ = subprocess.run(session_send.send_argv("--to", "builds", "--from", "nightly", "--text", detail),
                                   check=True, capture_output=True, text=True, timeout=send_budget.seconds())
            except (Exception, KeyboardInterrupt) as notice_error:
                print(f"Nightly build folder sweep on {machine}: notice failed: "
                      + " ".join(str(notice_error).splitlines()), flush=True)


@gate_failure_boundary()
def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"nightly-assigned", "nightly-check"}:
        nightly_parser = argparse.ArgumentParser(prog=f"gate.py {arguments[0]}", allow_abbrev=False)
        if arguments[0] == "nightly-assigned":
            _ = nightly_parser.add_argument("--unit", required=True)
            _ = nightly_parser.add_argument("--result", default="")
        class NightlyArguments(argparse.Namespace):
            unit: str = ""
            result: str = ""
        options = nightly_parser.parse_args(arguments[1:], namespace=NightlyArguments())
        try:
            return assign_nightly_red(options.unit, options.result) if arguments[0] == "nightly-assigned" else check_nightly_assignments()
        except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"REFUSED: {error}", file=sys.stderr, flush=True)
            return 1
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    add_suite_arguments(parser)
    for name in ("merge-branch", "unit-branch", "checkpoint", "previous-checkpoint", "unit", "phase"):
        _ = parser.add_argument(f"--{name}", default="")
    _ = parser.add_argument("--body", default="Checkpoint verified by the complete merge gate.")
    _ = parser.add_argument("--change-review", default="", help="the change-review list to add rows to")
    _ = parser.add_argument("--production", default="",
                            help="the production staff name (default: the calling showrunner's)")
    _ = parser.add_argument("--promote", action="store_true")
    _ = parser.add_argument("--main-repo", "--main-checkout", default="~/.claude")
    _ = parser.add_argument("--ssh", default="ssh")
    _ = parser.add_argument("--mac-host", default="mac")
    _ = parser.add_argument("--mac-repo", default="~/.claude")
    _ = parser.add_argument("--tests-only", action="store_true")
    _ = parser.add_argument("--affected", action="store_true", help="run affected tests in a temporary test folder")
    _ = parser.add_argument("--nightly", action="store_true", help="fetch and fully test origin/<merge-branch> in a shared clone")
    _ = parser.add_argument("--promote-only", action="store_true",
                            help="only promote origin/<merge-branch> to main and the Mac (needs --merge-branch)")
    args = cast(GateArguments, parser.parse_args(arguments))
    args.gate_job = gate_job_for_command(["gate.py", *arguments])
    if args.affected and (args.tests_only or args.nightly or args.promote_only or args.promote):
        parser.error("--affected cannot be combined with --tests-only, --nightly or promotion")
    if args.promote_only and not args.merge_branch:
        parser.error("--promote-only needs --merge-branch")
    if args.nightly and not args.merge_branch:
        parser.error("--nightly needs --merge-branch")
    if args.nightly and not (args.unit or args.production):
        parser.error("--nightly needs --unit or --production")
    if args.nightly and (args.tests_only or args.promote_only or args.promote):
        parser.error("--nightly cannot be combined with --tests-only or promotion")
    if args.modules and not (args.tests_only or args.affected):
        parser.error("--module needs --tests-only or --affected")
    if not args.tests_only and not args.affected and not args.promote_only and not args.nightly:
        required = ("merge_branch", "unit_branch", "checkpoint", "previous_checkpoint", "unit", "phase")
        missing = [name.replace("_", "-") for name in required if not getattr(args, name)]
        if missing:
            parser.error(f"required: {', '.join('--' + name for name in missing)}")
    if args.affected:
        with test_run_folder():
            return run_tests_only(args, SuiteMode.TARGETED)
    if args.tests_only:
        return run_tests_only(args, SuiteMode.GATE)
    try:
        if args.nightly:
            args.unit = _nightly_unit(args)
        checkout = Path(args.main_repo if args.promote_only else args.repo).expanduser().resolve()
        with scratch.copy_lock(checkout):
            if args.nightly:
                try:
                    return nightly(args)
                finally:
                    _sweep_nightly_build_folders()
            if args.promote_only:
                promote(args)
                production, review_list = change_review_list(args)
                if review_list is not None:
                    record_changes(checkout, review_list, production, args.merge_branch)
                return 0
            with gate_recovery(checkout):
                return merge_checkpoint(args)
    except (copies.CopyError, GateRefused, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        return report_gate_refusal(error)


def run_gate_cli(entry: Callable[[], int]) -> Never:
    with gate_failure_boundary(terminal=True):
        raise SystemExit(entry())


if __name__ == "__main__":
    run_gate_cli(main)
