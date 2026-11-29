#!/usr/bin/env python3
"""Choose admission from command arguments and manage the program scope."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import threading
import time
from typing import BinaryIO, TypedDict, Unpack

from scripts.lib import build_folders, atomic_file, cancellation, conf, process_start
from scripts.buildlog import store
from scripts.build_queue import admission_records
from scripts.build_queue import step_estimator
from scripts.lint import memory_admit
from scripts.build_queue import admission_client, admission_protocol as wire
import uuid


MACOS: bool = sys.platform == "darwin"
LINUX: bool = sys.platform == "linux"
PROGRAM_OWNERS = "QUEUE_PLACE_OWNERS"
TERMINATION_WAIT_SECONDS = 5.0


@dataclass(frozen=True)
class ConfiguredFirstPeak:
    pass


CONFIGURED_FIRST_PEAK = ConfiguredFirstPeak()


class ProgramPurpose(Enum):
    BATCH = auto()
    PROBE = auto()
    EDITOR_SERVER = auto()
    RUNNER = auto()


def program_purpose(argv: Sequence[str], *, batch: bool = False) -> ProgramPurpose:
    """Classify the complete command before admission or scope startup."""
    if not argv:
        raise QueuePlaceRefused("the program command is empty")
    if Path(argv[0]).name != "rust-analyzer":
        return ProgramPurpose.BATCH
    probes = conf.read("build_admission").words("program_probe_arguments.rust-analyzer")
    if len(argv) == 2 and argv[1] in probes:
        return ProgramPurpose.PROBE
    if not batch and len(argv) == 1:
        return ProgramPurpose.EDITOR_SERVER
    return ProgramPurpose.BATCH


@dataclass(frozen=True)
class UnreservedProgram:
    pass


@dataclass(frozen=True)
class UnmeasuredProbe:
    pass


class QueuePlaceRefused(Exception):
    """The program cannot acquire or keep its queue place."""


def no_hold_wait() -> None:
    pass


def in_builds_slice() -> bool:
    try:
        return "/builds.slice/" in Path("/proc/self/cgroup").read_text()
    except OSError:
        return False


def suite_scope_prefix() -> list[str]:
    if os.environ.get("BUILDLOG_SCOPE") == "0":
        print("Module scope skipped: BUILDLOG_SCOPE=0", flush=True)
        return []
    if in_builds_slice():
        print("Module scope skipped: gate already runs in builds.slice", flush=True)
        return []
    return probe_scope_prefix()


def probe_scope_prefix() -> list[str]:
    """Check whether the user manager can start a separate program scope."""
    prefix = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
              "--expand-environment=no", "--slice=builds.slice", "--"]
    try:
        probe = subprocess.run([*prefix, "true"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Module scope skipped: probe failed ({error})", flush=True)
        return []
    if probe.returncode:
        print(f"Module scope skipped: probe failed (exit {probe.returncode})", flush=True)
        return []
    print("Module scope: builds.slice", flush=True)
    return prefix


def wait_reasons(result: admission_records.AdmissionWaitSnapshot) -> tuple[str, ...]:
    return admission_client.wait_reasons(result)


class PopenArguments(TypedDict, total=False):
    cwd: str | Path
    env: Mapping[str, str]
    stdin: int | BinaryIO
    stdout: int | BinaryIO
    stderr: int | BinaryIO
    bufsize: int
    close_fds: bool
    pass_fds: Sequence[int]
    start_new_session: bool
    preexec_fn: Callable[[], None]


@dataclass(frozen=True)
class ProgramNotStarted:
    pass


@dataclass
class NoDescendantAdoption:
    pass


@dataclass
class ProgramTree:
    group: int
    adopter: wire.Owner | NoDescendantAdoption = field(default_factory=NoDescendantAdoption)
    observed: dict[int, str] = field(default_factory=dict[int, str])
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def live_members(self, scope_members: set[int], *, include_group: bool = True) -> dict[int, str]:
        """Retain observed descendants after a session change or reparenting."""
        with self.lock:
            group: set[int] = set()
            if MACOS:
                rows = [row for row in process_start.darwin_process_rows() if not row.state.startswith("Z")]
                processes = {row.pid: memory_admit.ProcessIdentity(row.parent, row.start) for row in rows}
                if include_group:
                    group = {row.pid for row in rows if row.group == self.group}
            else:
                processes = memory_admit.process_table(Path("/proc"))
                if include_group:
                    for pid in processes:
                        try:
                            if os.getpgid(pid) == self.group:
                                group.add(pid)
                        except ProcessLookupError:
                            continue
            roots = dict(self.observed)
            if isinstance(self.adopter, wire.Owner):
                roots[self.adopter.pid] = self.adopter.start_time
            members = memory_admit.process_tree(roots, processes)
            members.update(scope_members)
            members.update(group)
            if isinstance(self.adopter, wire.Owner):
                members.discard(self.adopter.pid)
            live = {pid: processes[pid].start for pid in members if pid in processes}
            self.observed = live
            return live


@dataclass
class ScopedProgram:
    """The published scope contains every program descendant."""


@dataclass
class StartedProgram:
    process: subprocess.Popen[bytes]
    stopped: threading.Event
    sampler: threading.Thread | UnmeasuredProbe
    tracking: ScopedProgram | ProgramTree
    record: Path


@dataclass(frozen=True)
class MacProgramLeader:
    """A native identity is valid in its boot session."""

    boot_id: str
    pid: int
    unique_id: int
    parent_unique_id: int
    version: int

    @classmethod
    def capture(cls, pid: int) -> MacProgramLeader:
        identity = process_start.darwin_process_identity(pid)
        return cls(process_start.darwin_boot_identity(), identity.pid, identity.unique_id,
                   identity.parent_unique_id, identity.version)

    @property
    def identity(self) -> process_start.DarwinProcessIdentity:
        return process_start.DarwinProcessIdentity(self.pid, self.unique_id, self.parent_unique_id, self.version)


@dataclass(frozen=True)
class NoNativeProgramLeader:
    """The program has no saved Mac identity."""


@dataclass(frozen=True)
class ProgramStart:
    holder: wire.Owner
    program: wire.Owner
    scope: str
    native_leader: MacProgramLeader | NoNativeProgramLeader = NoNativeProgramLeader()


def program_starts() -> Path:
    return store.root() / "program-starts"


def program_start(record: Path, holder: wire.Owner, argv: Sequence[str], *, scope: str = "") -> None:
    """Publish ownership before execution and reject a dead holder."""
    if admission_records.process_start_time(holder.pid) != holder.start_time:
        raise QueuePlaceRefused("the queue place holder exited before program startup")
    start = admission_records.process_start_time(os.getpid())
    if start is None:
        raise QueuePlaceRefused("the program has no live process identity")
    native_leader = MacProgramLeader.capture(os.getpid()) if MACOS and not scope else NoNativeProgramLeader()
    ownership = ProgramStart(holder, wire.Owner(os.getpid(), start), scope, native_leader)
    atomic_file.write_text_atomic(record, wire.encode_record(ownership))
    if admission_records.process_start_time(holder.pid) != holder.start_time:
        record.unlink(missing_ok=True)
        raise QueuePlaceRefused("the queue place holder exited during program publication")
    if isinstance(native_leader, MacProgramLeader):
        inherited = os.environ.get(PROGRAM_OWNERS, "")
        os.environ[PROGRAM_OWNERS] = f"{inherited}:{record.stem}" if inherited else record.stem
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
    os.execvp(argv[0], list(argv))


@contextmanager
def queue_place_folder() -> Generator[Path]:
    """Allocate and remove the folder without installing a signal handler."""
    with ExitStack() as cleanup:
        with cancellation.defer_cleanup_signals():
            path = cleanup.enter_context(build_folders.tool_folder("queue-place"))
        yield path


def cleanup_queue_place_folders() -> None:
    """Remove this account's temporary folders after their exact holders end."""
    prefix = build_folders.FOLDER_PREFIXES["queue-place"]
    for path in build_folders.inherited_temporary_parent().glob(prefix + "*"):
        fields = path.name[len(prefix):].split("-", 2)
        if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        holder = process_start.host_process_start(int(fields[0]))
        if isinstance(holder, process_start.Unreadable) or holder == process_start.Started(fields[1]):
            continue
        try:
            if not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.getuid():
                _ = build_folders.remove_build_folder(path, lambda: shutil.rmtree(path))
        except FileNotFoundError:
            pass


def cleanup_program_starts(configuration: admission_records.MemoryConfig | wire.RunnerExecutionTiming) -> None:
    """Stop recorded programs whose exact holders have ended."""
    directory = program_starts()
    if not directory.exists():
        return
    for path in directory.iterdir():
        target = atomic_file.temporary_target(path.name)
        if target is not None:
            atomic_file.remove_dead_temporary_files(directory / target)
    refusals: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = wire.parse_record(path.read_text(), ProgramStart)
        except FileNotFoundError:
            continue
        if isinstance(record.native_leader, MacProgramLeader):
            if not MACOS or process_start.darwin_boot_identity() != record.native_leader.boot_id:
                path.unlink(missing_ok=True)
                continue
        holder = process_start.host_process_start(record.holder.pid)
        if isinstance(holder, process_start.Unreadable) or holder == process_start.Started(record.holder.start_time):
            continue
        deadline = time.monotonic() + configuration.program_stop_seconds
        if record.scope:
            stop_scope(Path(record.scope), deadline, configuration.program_sample_seconds)
        elif isinstance(record.native_leader, MacProgramLeader):
            try:
                process_start.stop_darwin_marked_processes(PROGRAM_OWNERS, path.stem,
                    configuration.program_stop_seconds + TERMINATION_WAIT_SECONDS, leader=record.native_leader.identity)
            except process_start.DarwinCleanupUnreadable as error:
                refusals.append(f"cannot clean up program record {path}: {error}")
                continue
        else:
            program = process_start.host_process_start(record.program.pid)
            if MACOS:
                if isinstance(program, process_start.Unreadable) or program == process_start.Started(record.program.start_time):
                    refusals.append(f"cannot clean up program record {path}: missing native leader identity")
                    continue
                path.unlink(missing_ok=True)
                continue
            if isinstance(program, process_start.Unreadable):
                continue
            if not isinstance(program, process_start.Started) or program.start == record.program.start_time:
                tree = ProgramTree(record.program.pid)
                tree.observed[record.program.pid] = record.program.start_time
                stop_linux_tree(tree, deadline, configuration.program_sample_seconds)
        path.unlink(missing_ok=True)
    if refusals:
        raise QueuePlaceRefused("\n".join(refusals))


def scope_start(sidecar: Path, holder_pid: int, holder_start: str, argv: Sequence[str], *, record: Path) -> None:
    """Publish the scope and confirm its holder before the program starts."""
    if admission_records.process_start_time(holder_pid) != holder_start:
        raise QueuePlaceRefused("the queue place holder exited before scope startup")
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::") and "/builds.slice/" in line:
            scope = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
            atomic_file.atomic_sample(sidecar, str(scope) + "\n")
            if admission_records.process_start_time(holder_pid) != holder_start:
                raise QueuePlaceRefused("the queue place holder exited during scope publication")
            program_start(record, wire.Owner(holder_pid, holder_start), argv, scope=sidecar.read_text().strip())
    raise QueuePlaceRefused("the program did not enter its memory scope")


def stop_scope(scope: Path, deadline: float, sample_seconds: float) -> None:
    """Stop scope members until the scope is empty."""
    stop_by = deadline + TERMINATION_WAIT_SECONDS
    while members := memory_admit.scope_members(scope):
        now = time.monotonic()
        if now >= stop_by:
            raise TimeoutError(f"the program scope did not stop: {scope}")
        number = signal.SIGKILL if now >= deadline else signal.SIGTERM
        killed_scope = False
        if number == signal.SIGKILL:
            try:
                _ = (scope / "cgroup.kill").write_text("1\n")
                killed_scope = True
            except FileNotFoundError:
                pass
        if not killed_scope:
            with ExitStack() as descriptors:
                pinned: dict[int, int] = {}
                for pid in members:
                    try:
                        pinned[pid] = descriptors.enter_context(process_start.linux_exit_descriptor(pid))
                    except ProcessLookupError:
                        pass
                for pid in pinned.keys() & memory_admit.scope_members(scope):
                    signal_linux_process(pinned[pid], number)
        time.sleep(min(sample_seconds, max(0, (deadline if number == signal.SIGTERM else stop_by) - time.monotonic())))


def signal_linux_process(descriptor: int, number: signal.Signals) -> None:
    try:
        _ = (signal.pidfd_send_signal(descriptor, number) if sys.platform == "linux"
             else process_start.unavailable_exit_descriptor(descriptor))
    except ProcessLookupError:
        pass
    except OSError as error:
        error.add_note(f"cannot send {number.name} through pidfd {descriptor}")
        raise


def stop_linux_tree(tree: ProgramTree, deadline: float, sample_seconds: float, *, include_group: bool = True) -> None:
    stop_by = deadline + TERMINATION_WAIT_SECONDS
    while members := tree.live_members(set(), include_group=include_group):
        now = time.monotonic()
        if now >= stop_by:
            raise TimeoutError(f"the program tree did not stop: {sorted(members)}")
        number = signal.SIGKILL if now >= deadline else signal.SIGTERM
        for pid, start in members.items():
            try:
                with process_start.linux_exit_descriptor(pid) as descriptor:
                    reading = process_start.host_process_start(pid)
                    if isinstance(reading, process_start.Unreadable):
                        raise PermissionError(f"cannot read ownership of process {pid}: {reading.reason}")
                    if reading == process_start.Started(start):
                        signal_linux_process(descriptor, number)
            except ProcessLookupError:
                pass
        time.sleep(min(sample_seconds, max(0, (deadline if number == signal.SIGTERM else stop_by) - time.monotonic())))


def program_members(tree: ProgramTree, sidecar: Path) -> dict[int, str]:
    """Find observed tree members and scope members, including nested scopes."""
    members: set[int] = set()
    try:
        scope = sidecar.read_text().strip()
        if scope:
            members = memory_admit.scope_members(Path(scope))
    except FileNotFoundError:
        pass
    return tree.live_members(members)


def program_has_exited(process: subprocess.Popen[bytes]) -> bool:
    return process.returncode is not None or process_start.wait_for_child_exit(process.pid, block=False)


def force_reap_program_child(process: subprocess.Popen[bytes]) -> None:
    """Stop and reap the direct child after the watcher finishes."""
    try:
        process.kill()
    finally:
        _ = process.wait(timeout=TERMINATION_WAIT_SECONDS)


@dataclass
class QueuePlace:
    path: Path
    sidecar: Path
    peak_bytes: int = 0
    wave_at: float = 0.0
    status: int = 1
    program: ProgramNotStarted | StartedProgram = field(default_factory=ProgramNotStarted, init=False)
    on_started: Callable[[], None] = no_hold_wait
    configuration: admission_records.MemoryConfig | wire.RunnerExecutionTiming = field(kw_only=True, repr=False)
    purpose: ProgramPurpose = field(default=ProgramPurpose.BATCH, kw_only=True)
    arguments: tuple[str, ...] = field(default=(), kw_only=True)
    before_reap: Callable[[], None] = field(default_factory=lambda: no_hold_wait, init=False, repr=False)
    _samples: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def publish_sample(self, suffix: str, value: str) -> None:
        path = self.path.with_suffix(suffix)
        atomic_file.atomic_sample(path, value)
        if self.purpose == ProgramPurpose.RUNNER:
            path.chmod(0o644)

    def observe(self, peak_bytes: int, current_bytes: int) -> None:
        """Publish the existing peak and near-peak evidence in bytes."""
        with self._samples:
            now = datetime.now(UTC).timestamp()
            if peak_bytes > self.peak_bytes:
                self.publish_sample(".max", f"{peak_bytes}\n")
                self.peak_bytes = peak_bytes
                self.publish_sample(".wave", f"{peak_bytes} {int(now)}\n")
                self.wave_at = now
            elif self.peak_bytes and current_bytes >= self.peak_bytes / 2 and now - self.wave_at >= self.configuration.peak_wave_seconds:
                self.publish_sample(".wave", f"{self.peak_bytes} {int(now)}\n")
                self.wave_at = now

    def popen(self, argv: Sequence[str], **popen_arguments: Unpack[PopenArguments]) -> subprocess.Popen[bytes]:
        if isinstance(self.program, StartedProgram):
            raise QueuePlaceRefused("a queue place can start only one program")
        if self.arguments and tuple(argv) != self.arguments:
            raise QueuePlaceRefused("the program arguments changed after the purpose decision")
        if not popen_arguments.get("start_new_session", True):
            raise QueuePlaceRefused("a queued program must start in its own process group")
        popen_arguments["start_new_session"] = True
        prefix: list[str] = []
        if self.purpose not in (ProgramPurpose.PROBE, ProgramPurpose.RUNNER) and os.environ.get("BUILDLOG_SCOPE") != "0":
            if not MACOS:
                with redirect_stdout(sys.stderr):
                    prefix = probe_scope_prefix()
            if not prefix and (not MACOS or os.environ.get("BUILDLOG_SCOPE") == "1"):
                raise QueuePlaceRefused(
                    "the queued program requires a memory scope; set BUILDLOG_SCOPE=0 only for tests")
        holder_pid = os.getpid()
        holder_start = admission_records.process_start_time(holder_pid)
        if holder_start is None:
            raise QueuePlaceRefused("the queue place holder has no live process identity")
        cleanup_program_starts(self.configuration)
        directory = program_starts()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = directory / (uuid.uuid4().hex + ".json")
        wrapper = [sys.executable, str(Path(__file__).resolve())]
        command = ([*prefix, *wrapper, "--scope-start", str(self.sidecar), str(holder_pid), holder_start, str(record), *argv]
                   if prefix else [*wrapper, "--program-start", str(record), str(holder_pid), holder_start, *argv])
        with cancellation.defer_cleanup_signals():
            process = subprocess.Popen(command, **popen_arguments)
            stopped = threading.Event()
            tracking: ScopedProgram | ProgramTree = ScopedProgram()
            if not prefix:
                tracking = ProgramTree(process.pid)
                if self.purpose == ProgramPurpose.RUNNER and LINUX:
                    tracking.adopter = wire.Owner(holder_pid, holder_start)
                start = admission_records.process_start_time(process.pid)
                if start is not None:
                    tracking.observed[process.pid] = start
            sampler = (UnmeasuredProbe() if self.purpose == ProgramPurpose.PROBE else
                       threading.Thread(target=self._sample, args=(tracking, stopped), daemon=True))
            self.program = StartedProgram(process, stopped, sampler, tracking, record)
            while not record.exists():
                if program_has_exited(process) and not record.exists():
                    raise QueuePlaceRefused("the program exited before it published its ownership")
                time.sleep(self.configuration.program_sample_seconds)
            if isinstance(sampler, threading.Thread):
                cancellation.start_masked_thread(sampler)
            self.on_started()
        return process

    def _sample(self, tracking: ScopedProgram | ProgramTree, stopped: threading.Event) -> None:
        while True:
            try:
                scope = self.sidecar.read_text().strip()
                if scope:
                    reading = memory_admit.slice_working_set(Path(scope))
                    if isinstance(reading.anonymous, admission_records.AnonymousRunUse):
                        self.observe(reading.anonymous.bytes, reading.anonymous.bytes)
                elif isinstance(tracking, ProgramTree):
                    members = program_members(tracking, self.sidecar)
                    proc = Path(os.environ.get("BUILDLOG_PROC", "/proc"))
                    matching = set(members)
                    if proc != Path("/proc"):
                        processes = memory_admit.process_table(proc)
                        matching = {pid for pid, start in members.items()
                                    if pid in processes and processes[pid].start == start}
                    if proc == Path("/proc") and MACOS:
                        resident = sum(row.rss_kib for row in process_start.darwin_process_rows()
                                       if members.get(row.pid) == row.start) * 1024
                        reading = admission_records.MeasuredMemory(resident)
                    else:
                        reading = memory_admit.process_memory(matching, proc)
                    if self.purpose == ProgramPurpose.RUNNER:
                        if isinstance(reading.anonymous, admission_records.AnonymousRunUse):
                            self.observe(reading.anonymous.bytes, reading.anonymous.bytes)
                    else:
                        self.observe(reading.bytes, reading.bytes)
            except (OSError, ValueError, StopIteration):
                pass  # A process or scope can disappear between sampling reads.
            if stopped.wait(self.configuration.program_sample_seconds):
                return

    def finish(self, *, failed: bool = False) -> None:
        observed: int | process_start.ChildStillRunning = process_start.ChildStillRunning()
        try:
            if not isinstance(self.program, StartedProgram):
                self.before_reap()
                return
            program = self.program
            process = program.process
            try:
                with ExitStack() as cleanup:
                    _ = cleanup.callback(self.before_reap)
                    sampler_cleanup = cleanup.enter_context(ExitStack())
                    if isinstance(program.sampler, threading.Thread) and program.sampler.ident is not None:
                        _ = sampler_cleanup.callback(self._join_sampler, program.sampler)
                    _ = sampler_cleanup.callback(program.stopped.set)
                    try:
                        observed = (process.returncode if process.returncode is not None else
                                    process_start.observe_child_exit(process.pid, block=False))
                    except BaseException:
                        try:
                            sampler_cleanup.close()
                        finally:
                            self._stop_program(program, include_group=False)
                        raise
                    else:
                        self._stop_program(program)
                _ = process.wait(timeout=TERMINATION_WAIT_SECONDS)
            except BaseException:
                force_reap_program_child(process)
                raise
            program.record.unlink(missing_ok=True)
        except BaseException as error:
            self._set_final_status(observed, failed=failed, cleanup_failed=True)
            if isinstance(error, process_start.DarwinCleanupUnreadable) and isinstance(self.program, StartedProgram):
                raise QueuePlaceRefused(f"cannot clean up program record {self.program.record}: {error}") from error
            raise
        self._set_final_status(observed, failed=failed, cleanup_failed=False)

    def _set_final_status(self, observed: int | process_start.ChildStillRunning, *,
                          failed: bool, cleanup_failed: bool) -> None:
        if isinstance(observed, int) and not failed:
            self.status = observed
        if cleanup_failed and self.status == 0:
            self.status = 1

    @staticmethod
    def _join_sampler(sampler: threading.Thread) -> None:
        sampler.join(timeout=TERMINATION_WAIT_SECONDS)
        if sampler.is_alive():
            raise TimeoutError("the program sampler did not stop")

    def _stop_program(self, program: StartedProgram, *, include_group: bool = True) -> None:
        config = self.configuration
        deadline = time.monotonic() + config.program_stop_seconds
        if isinstance(program.tracking, ScopedProgram):
            stop_scope(Path(self.sidecar.read_text().strip()), deadline, config.program_sample_seconds)
            return
        if MACOS:
            try:
                native_leader = wire.parse_record(program.record.read_text(), ProgramStart).native_leader
            except FileNotFoundError as error:
                raise QueuePlaceRefused(f"missing program record {program.record}") from error
            if not isinstance(native_leader, MacProgramLeader):
                raise QueuePlaceRefused(f"missing native leader identity in {program.record}")
            process_start.stop_darwin_marked_processes(PROGRAM_OWNERS, program.record.stem,
                config.program_stop_seconds + TERMINATION_WAIT_SECONDS, leader=native_leader.identity)
            return
        stop_linux_tree(program.tracking, deadline, config.program_sample_seconds, include_group=include_group)


@dataclass(frozen=True)
class RefreshedRequest:
    """A step or program request that the client rebuilds while it waits."""
    refresh: Callable[[], wire.AdmitRequest]


@dataclass(frozen=True)
class RefreshedLaunch:
    """A launch request: the service admits the start and keeps no reservation."""
    refresh: Callable[[], wire.LaunchRequest]


QueueRequest = RefreshedRequest | wire.ServiceEstimateRequest
QueueReply = wire.Admitted | wire.LaunchAdmitted | wire.Refused | admission_client.LeftQueue


def request_place(request: QueueRequest | RefreshedLaunch, output: admission_client.WaitOutput, *,
                  before_check: Callable[[], None] = no_hold_wait) -> QueueReply:
    """Send a queue request and wait for its answer.

    This is the one place that requests a build queue place.
    """
    if isinstance(request, RefreshedRequest):
        return admission_client.wait_for_admission(request.refresh, output, attempt=before_check)
    if isinstance(request, RefreshedLaunch):
        return admission_client.wait_for_launch(request.refresh, output)
    return admission_client.service_admit(request, output)


def release_place(reservation: str, status: int | admission_client.ReleaseStatusAtSend,
                  timing: wire.CleanupTiming) -> wire.Ok | wire.Refused:
    """End a reservation with its holder's status. This is the one place that releases."""
    with cancellation.defer_cleanup_signals():
        return admission_client.release(reservation, status, timing)


@dataclass
class HeldReservation:
    grant: wire.Admitted
    status: int | admission_client.ReleaseStatusAtSend = 1


@contextmanager
def held_reservation(request: QueueRequest, *,
                     before_check: Callable[[], None] = no_hold_wait) -> Generator[HeldReservation]:
    """Wait for admission, then release the grant with the holder's status."""
    # service_admit sets the service estimate timing on the output.
    output = admission_client.WaitOutput()
    reply = request_place(request, output, before_check=before_check)
    if isinstance(reply, wire.Refused):
        raise QueuePlaceRefused(reply.reason)
    if not isinstance(reply, wire.Admitted):
        raise QueuePlaceRefused("left the admission queue")
    output.finished()
    held = HeldReservation(reply)
    try:
        yield held
    finally:
        _ = release_place(reply.reservation, held.status, reply.cleanup_timing)


@contextmanager
def queue_place(program: str | Sequence[str], repo: Path, *, batch: bool = False,
                sizing: admission_records.HistoryPeakSizing | ConfiguredFirstPeak = CONFIGURED_FIRST_PEAK,
                before_check: Callable[[], None] = no_hold_wait) -> Generator[QueuePlace]:
    """Use full commands for purpose selection; retain named batch reservations.

    A complete Cargo command sizes from its step history, as each Cargo step does.
    """
    # A name requests a batch place. A complete command permits purpose selection.
    try:
        if isinstance(program, str):
            arguments: tuple[str, ...] = ()
            name, purpose = program, ProgramPurpose.BATCH
        else:
            arguments = tuple(program)
            purpose = program_purpose(arguments, batch=batch)
            name = Path(program[0]).name
        config = step_estimator.memory_config()
    except conf.Unusable as error:
        raise QueuePlaceRefused(str(error)) from error
    estimate: admission_records.HistoryPeakSizing | ConfiguredFirstPeak | admission_records.InferFromArgv = sizing
    if purpose == ProgramPurpose.BATCH and arguments and name == "cargo" and isinstance(sizing, ConfiguredFirstPeak):
        estimate = admission_records.INFER_FROM_ARGV
    if purpose == ProgramPurpose.BATCH and isinstance(estimate, ConfiguredFirstPeak):
        first = config.program_first_peaks.get(name)
        if first is None:
            raise QueuePlaceRefused(f"no first peak for {name} in build_admission.conf [memory]; {conf.path('build_admission')}: program_first_peak_gib.{name} is missing or invalid")
        estimate = admission_records.HistoryPeakSizing(first, admission_records.FirstProgramPeak(first), 0.0)
    cleanup_program_starts(config)
    cleanup_queue_place_folders()
    pid = os.getpid()
    start = admission_records.process_start_time(pid)
    if start is None:
        raise QueuePlaceRefused("owner no longer exists")
    # The reservation ends before its folder: the service can read the sidecar until release.
    with queue_place_folder() as temporary, ExitStack() as reservation:
        sidecar = temporary / "program.cgroup"
        atomic_file.atomic_sample(sidecar, "")
        grant: HeldReservation | UnreservedProgram = UnreservedProgram()
        if purpose == ProgramPurpose.BATCH:
            assert not isinstance(estimate, ConfiguredFirstPeak)
            profile = (estimate if isinstance(estimate, admission_records.InferFromArgv) else
                       admission_records.ProgramProfile(name, str(Path.home() / ".claude"), str(repo.resolve()), estimate))
            start = admission_records.process_start_time(pid)
            if start is None:
                raise QueuePlaceRefused("owner no longer exists")
            owner, episode, since = wire.Owner(pid, start), uuid.uuid4().hex, time.time()
            def refresh() -> wire.AdmitRequest:
                return admission_client.step_request(list(arguments) or [name], str(repo), owner, since, str(sidecar), episode, profile)
            grant = reservation.enter_context(held_reservation(RefreshedRequest(refresh), before_check=before_check))
        sample_path = (Path(grant.grant.max_path).with_suffix("") if isinstance(grant, HeldReservation)
                       else temporary / "program")
        place = QueuePlace(sample_path, sidecar, configuration=config, purpose=purpose, arguments=arguments)
        failed = False
        try:
            yield place
        except BaseException as error:
            failed = True
            place.status = (128 + signal.SIGINT if isinstance(error, KeyboardInterrupt) else
                            error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1)
            raise
        finally:
            try:
                with cancellation.defer_cleanup_signals():
                    place.finish(failed=failed)
            except KeyboardInterrupt:
                place.status = place.status or (128 + signal.SIGINT)
                raise
            except BaseException:
                place.status = place.status or 1
                raise
            finally:
                if isinstance(grant, HeldReservation):
                    grant.status = place.status


class ShellArguments(argparse.Namespace):
    command: str = ""
    pid: int = 0
    since: float = 0.0
    sidecar: str = ""
    shell_state: Path | None = None
    wait_events: bool = False
    argv: list[str] = []
    reservation: str = ""
    status: int = 0


SHELL_ACTIONS = ("admit", "launch", "release")


def shell_arguments(argv: list[str]) -> ShellArguments:
    parser = argparse.ArgumentParser(prog="queue_place.py",
                                     description="Wait for a shell step's queue place, or release it.")
    actions = parser.add_subparsers(dest="command", required=True)
    for name in ("admit", "launch"):
        wait = actions.add_parser(name)
        _ = wait.add_argument("--pid", type=int, default=os.getppid())
        _ = wait.add_argument("--since", type=float, default=0.0)
        _ = wait.add_argument("--sidecar", default="")
        _ = wait.add_argument("--shell-state", type=Path)
        _ = wait.add_argument("--wait-events", action="store_true")
        _ = wait.add_argument("argv", nargs=argparse.REMAINDER)
    release = actions.add_parser("release")
    _ = release.add_argument("reservation")
    _ = release.add_argument("status", type=int)
    return parser.parse_args(argv, namespace=ShellArguments())


def shell_wait(args: ShellArguments) -> int:
    """Wait for a shell step's place and write the grant as shell assignments.

    The step's shell releases the reservation later with the release action.
    """
    output = admission_client.WaitOutput(on_event=(lambda event: print(event, flush=True))
                                         if args.wait_events else lambda _event: None)
    launching = args.command == "launch"
    outcome = "Refused"
    try:
        owner_start = admission_records.process_start_time(args.pid)
        if owner_start is None:
            print("memory admission check failed (owner no longer exists); step refused", file=sys.stderr)
            return 2
        owner, episode = wire.Owner(args.pid, owner_start), uuid.uuid4().hex
        since = args.since or admission_client.CLOCK.now()
        run = admission_client.parse_run_identity(os.environ.get("BUILDLOG_RUN", ""))
        step_argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv

        def refresh() -> wire.AdmitRequest:
            return admission_client.step_request(step_argv, os.getcwd(), owner, since, args.sidecar, episode, run=run)

        def refresh_launch() -> wire.LaunchRequest:
            request = refresh()
            return wire.LaunchRequest(episode, owner, since, request.identity, request.profile)

        grant = request_place(RefreshedLaunch(refresh_launch) if launching else RefreshedRequest(refresh), output)
        if isinstance(grant, admission_client.LeftQueue):
            outcome = "LeftQueue"
            output.finished(left=True)
            if args.shell_state is not None:
                _ = args.shell_state.write_text("BUILDLOG_MEM_OUTCOME=LeftQueue\nBUILDLOG_MEM_WAIT_S="
                    + str(output.elapsed_seconds()) + "\n")
            return 75
        if isinstance(grant, wire.Refused):
            output.deadline_reached = launching and grant.reason == admission_client.LAUNCH_WAIT_LIMIT_REASON
            return 2
        if args.shell_state is not None:
            try:
                admission_client.write_shell_grant(args.shell_state, grant, output.elapsed_seconds())
            except BaseException:
                if isinstance(grant, wire.Admitted):
                    _ = release_place(grant.reservation, 1, grant.cleanup_timing)
                raise
        outcome = "Granted"
        output.finished()
        if not args.wait_events:
            print(wire.encode_reply(grant), end="")
        return 0
    except wire.AdmissionUnavailable as error:
        print(f"admission service unavailable: {error.reason}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as error:
        print(f"memory admission check failed ({str(error) or 'checker returned an error'}); step refused", file=sys.stderr)
        return 2
    finally:
        if output.held:
            output.on_event("done")
        if args.shell_state is not None:
            try:
                with args.shell_state.open("a") as state:
                    _ = state.write(f"BUILDLOG_MEM_WAIT_S={output.elapsed_seconds()}\n"
                                    + f"BUILDLOG_MEM_OUTCOME={outcome}\n")
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    """Run a program in its queue place, or serve a shell step's admit, launch or release."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 5 and argv[0] == "--scope-start":
        scope_start(Path(argv[1]), int(argv[2]), argv[3], argv[5:], record=Path(argv[4]))
        return 0
    if len(argv) >= 5 and argv[0] == "--program-start":
        program_start(Path(argv[1]), wire.Owner(int(argv[2]), argv[3]), argv[4:])
        return 0
    if argv[:1] and argv[0] in SHELL_ACTIONS:
        args = shell_arguments(argv)
        if args.command == "release":
            reply = release_place(args.reservation, args.status, admission_client.saved_cleanup_timing())
            if isinstance(reply, wire.Refused):
                return 2
            print(wire.encode_record(reply))
            return 0
        return shell_wait(args)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    try:
        with queue_place(argv, Path.cwd()) as place:
            process = place.popen(argv)
            if not process_start.wait_for_child_exit(process.pid):
                raise QueuePlaceRefused("the queued program exit could not be observed")
        return place.status
    except QueuePlaceRefused as error:
        print(f"queue place: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
