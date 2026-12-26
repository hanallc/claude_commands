#!/usr/bin/env python3
"""Choose admission from command arguments and manage the program scope."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, auto
import math
import os
from pathlib import Path
import select
import signal
import shlex
import subprocess
import sys
import threading
import time
from typing import BinaryIO, TypedDict, Unpack

from scripts.lib import build_folders, atomic_file, cancellation, conf
from scripts.lib.descendants import reap_exited_children
from scripts.lib.run_number import typed_run_number
from scripts.buildlog import repository, store
from scripts.build_queue import admission_records, placement
from scripts.build_queue import program_start as startup
from scripts.build_queue import step_estimator
from scripts.lint import memory_admit
from scripts.build_queue import admission_client, admission_protocol as wire
from scripts.build_queue.admission_wire import WITHDRAWN_REASON
import uuid


DETACHED_SLICE_ENV = "DETACHED_RUN_SLICE"


@dataclass(frozen=True)
class ConfiguredFirstPeak:
    pass


CONFIGURED_FIRST_PEAK = ConfiguredFirstPeak()


@dataclass(frozen=True)
class ClaudeProgramRow:
    """The row shows the ~/.claude repository and keeps the verify call of its shell."""


@dataclass(frozen=True)
class RepositoryProgramRow:
    """The row shows this repository and holds no verify place."""
    repository: str


CLAUDE_PROGRAM_ROW = ClaudeProgramRow()
_SCOPE_TRACE_SAMPLING = wire.ScopeTraceSampling()
_NO_CARGO_FOLDER = placement.NoCargoFolder()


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


def refused_status(error: Exception) -> int:
    """Print why the program did not start, and give the exit status."""
    if str(error).startswith("Withdrawn: "):
        print(error, file=sys.stderr)
        return PLACE_ONCE_REFUSED
    if admission_client.replacement_refused(str(error)):
        # The client printed the service's refusal of the --replace run numbers.
        return 2
    print(f"queue place: {error}", file=sys.stderr)
    return 1


class ProgramStillRuns(Exception):
    """The program did not end after SIGKILL.

    The end of a place prints it and keeps the program's status. The queue then counts the scope as unowned memory.
    """


StopTiming = admission_records.MemoryConfig | wire.RunnerExecutionTiming


def no_hold_wait() -> None:
    pass


def in_builds_slice() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return "/builds.slice/" in Path("/proc/self/cgroup").read_text()
    except OSError:
        return False


def suite_scope_prefix() -> list[str]:
    if os.environ.get("BUILDLOG_SCOPE") == "0":
        print("Module scope skipped: BUILDLOG_SCOPE=0", flush=True)
        return []
    if not os.environ.get(DETACHED_SLICE_ENV) and in_builds_slice():
        print("Module scope skipped: gate already runs in builds.slice", flush=True)
        return []
    return probe_scope_prefix()


def probe_scope_prefix() -> list[str]:
    """Check whether the user manager can start a separate program scope."""
    if sys.platform != "linux":
        return []
    slice_name = os.environ.get(DETACHED_SLICE_ENV) or "builds.slice"
    prefix = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
              "--expand-environment=no", f"--slice={slice_name}", "--"]
    try:
        probe = subprocess.run([*prefix, "true"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Module scope skipped: probe failed ({error})", flush=True)
        return []
    if probe.returncode:
        print(f"Module scope skipped: probe failed (exit {probe.returncode})", flush=True)
        return []
    print(f"Module scope: {slice_name}", flush=True)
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

    def live_members(self, scope_members: set[int]) -> dict[int, str]:
        """Retain observed descendants after a session change or reparenting."""
        with self.lock:
            processes = memory_admit.process_table(Path("/proc"))
            roots = dict(self.observed)
            if isinstance(self.adopter, wire.Owner):
                roots[self.adopter.pid] = self.adopter.start_time
            members = memory_admit.process_tree(roots, processes)
            members.update(scope_members)
            for pid in processes:
                try:
                    if os.getpgid(pid) == self.group:
                        members.add(pid)
                except ProcessLookupError:
                    continue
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


def program_starts() -> Path:
    return store.root() / "program-starts"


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
        if admission_records.process_start_time(int(fields[0])) == fields[1]:
            continue
        try:
            if not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.getuid():
                _ = build_folders.remove_build_folder(path)
        except FileNotFoundError:
            pass


def cleanup_program_starts(configuration: StopTiming) -> None:
    """Stop recorded programs whose exact holders have ended."""
    directory = program_starts()
    if not directory.exists():
        return
    for path in directory.iterdir():
        target = atomic_file.temporary_target(path.name)
        if target is not None:
            atomic_file.remove_dead_temporary_files(directory / target)
    for path in directory.glob("*.json"):
        try:
            record = wire.parse_record(path.read_text(), startup.ProgramStart)
        except FileNotFoundError:
            continue
        if admission_records.process_start_time(record.holder.pid) == record.holder.start_time:
            continue
        try:
            if record.scope:
                stop_scope(Path(record.scope), configuration)
            else:
                start = admission_records.process_start_time(record.program.pid)
                if start is None or start == record.program.start_time:
                    tree = ProgramTree(record.program.pid)
                    tree.observed[record.program.pid] = record.program.start_time
                    stop_members(lambda: tree.live_members(set()), signal_tree, configuration)
            path.unlink(missing_ok=True)
        except ProgramStillRuns as error:
            # The record stays, so the next start tries again.
            print(f"queue place: {error}", file=sys.stderr)


def stop_members[Members: Collection[int]](live: Callable[[], Members],
                                          send: Callable[[Members, signal.Signals], None], timing: StopTiming) -> None:
    """Send SIGTERM until program_stop_seconds, then SIGKILL for the same time, until no member is live."""
    kill_at = time.monotonic() + timing.program_stop_seconds
    refuse_at = math.inf
    while members := live():
        now = time.monotonic()
        if now < kill_at:
            send(members, signal.SIGTERM)
            time.sleep(min(timing.program_sample_seconds, max(0, kill_at - time.monotonic())))
            continue
        if now >= refuse_at:
            raise ProgramStillRuns(f"processes {sorted(members)} still run {timing.program_stop_seconds:g} s after SIGKILL")
        send(members, signal.SIGKILL)
        refuse_at = min(refuse_at, now + timing.program_stop_seconds)
        time.sleep(timing.program_sample_seconds)


def signal_processes(pids: Collection[int], number: signal.Signals) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, number)


def signal_tree(members: Mapping[int, str], number: signal.Signals) -> None:
    """Signal each member that still has its observed start time."""
    signal_processes([pid for pid, start in members.items() if admission_records.process_start_time(pid) == start],
                     number)


def stop_scope(scope: Path, timing: StopTiming) -> None:
    """Stop scope members until the scope is empty."""
    def send(members: set[int], number: signal.Signals) -> None:
        if number == signal.SIGKILL:
            with suppress(FileNotFoundError):
                _ = (scope / "cgroup.kill").write_text("1\n")
                return
        signal_processes(members, number)

    stop_members(lambda: memory_admit.scope_members(scope), send, timing)


def stop_scoped_program(sidecar: Path, leader: Callable[[], set[int]], timing: StopTiming) -> None:
    """Stop the scope of the program, or its leader when the leader has not published a scope."""
    if not sidecar.read_text().strip():
        # The leader publishes its scope before it starts the program.
        stop_members(leader, signal_processes, timing)
    if scope := sidecar.read_text().strip():
        stop_scope(Path(scope), timing)


def wait_for_leader(leader: Callable[[], set[int]], timing: StopTiming) -> None:
    """Reap the leader. It can leave its scope before its exit completes."""
    for pid in leader():
        descriptor = os.pidfd_open(pid)
        try:
            exited = select.poll()
            exited.register(descriptor, select.POLLIN)
            if not exited.poll(math.ceil(timing.program_stop_seconds * 1000)):
                raise ProgramStillRuns(f"process {pid} still runs outside its stopped scope")
        finally:
            os.close(descriptor)
        _ = leader()


def running_child(child: int) -> set[int]:
    """Name the child of this process while it runs, and reap it after its end."""
    try:
        ended, _ = os.waitpid(child, os.WNOHANG)
    except ChildProcessError:
        return set()  # Bash has the status of a program that it saw end.
    return set() if ended else {child}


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


@dataclass
class QueuePlace:
    path: Path
    sidecar: Path
    peak_bytes: int = 0
    wave_at: float = 0.0
    status: int = 1
    program: ProgramNotStarted | StartedProgram = field(default_factory=ProgramNotStarted, init=False)
    on_started: Callable[[], None] = no_hold_wait
    configuration: StopTiming = field(kw_only=True, repr=False)
    purpose: ProgramPurpose = field(default=ProgramPurpose.BATCH, kw_only=True)
    arguments: tuple[str, ...] = field(default=(), kw_only=True)
    reservation: HeldReservation | UnreservedProgram = field(default_factory=UnreservedProgram, kw_only=True)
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

    def child_environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        """Mark children that run under this reservation."""
        child = dict(environment)
        if isinstance(self.reservation, HeldReservation):
            grant = self.reservation.grant
            directory = Path(grant.max_path).parent.resolve()
            socket_path = wire.admission_socket_path().resolve()
            cpu_pool = admission_client.cpu_pool_path().resolve()
            child[admission_client.RESERVED_STEP_ENV] = (
                f"{grant.reservation}\t{os.getpid()}\t{directory}\t{socket_path}\t{cpu_pool}")
        return child

    def program_command(self, argv: Sequence[str], prefix: Sequence[str], holder_pid: int,
                        holder_start: str) -> tuple[Path, list[str]]:
        """Give the ownership record path and the command that publishes it and then runs argv."""
        cleanup_program_starts(self.configuration)
        directory = program_starts()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = directory / (uuid.uuid4().hex + ".json")
        wrapper = [sys.executable, str(Path(__file__).with_name("program_start.py").resolve())]
        reservation = (startup.ScopeReservation.HELD if isinstance(self.reservation, HeldReservation)
                       else startup.ScopeReservation.UNRESERVED)
        command = ([*prefix, *wrapper, "--scope-start", *reservation.arguments(), str(self.sidecar), str(holder_pid),
                    holder_start, str(record), *argv]
                   if prefix else [*wrapper, "--program-start", str(record), str(holder_pid), holder_start, *argv])
        return record, command

    def wait_in_shell(self, argv: Sequence[str], pass_fds: Sequence[int]) -> None:
        """Replace this holder with queue_place_wait.sh while the scoped program runs (List 2710).

        Bash starts the program, samples its scope and waits for it, so no Python process stays during the run.
        The holder keeps its pid, start time and command line, so the queue and the Kill route still know it.
        Bash then runs queue_place.py --shell-wait-end, which stops the scope and releases the reservation.
        Only the cargo wrapper route uses it. Return with nothing started when the shell wait cannot run;
        the caller then uses popen.
        """
        if (sys.platform != "linux" or self.purpose != ProgramPurpose.BATCH or not argv or Path(argv[0]).name != "cargo"
                or not isinstance(self.reservation, HeldReservation) or isinstance(self.program, StartedProgram)
                or os.environ.get("BUILDLOG_SCOPE") == "0" or (self.arguments and tuple(argv) != self.arguments)):
            return
        holder_pid = os.getpid()
        holder_start = admission_records.process_start_time(holder_pid)
        with redirect_stdout(sys.stderr):
            prefix = probe_scope_prefix()
        if holder_start is None or not prefix:
            return
        record, command = self.program_command(argv, prefix, holder_pid, holder_start)
        reserved = admission_client.RESERVED_STEP_ENV
        folder = self.sidecar.parent
        program = ["setsid", "env", f"{reserved}={self.child_environment({})[reserved]}", *command]
        state = {"record": str(record), "sidecar": str(self.sidecar), "peak_file": str(self.path.with_suffix(".max")),
                 "wave_file": str(self.path.with_suffix(".wave")),
                 "sample_seconds": str(self.configuration.program_sample_seconds),
                 "stop_seconds": str(math.ceil(self.configuration.program_stop_seconds)),
                 "wave_seconds": str(int(self.configuration.peak_wave_seconds))}
        lines = [f"command=({shlex.join(program)})", *(f"{key}={shlex.quote(text)}" for key, text in state.items())]
        _ = (folder / SHELL_WAIT_STATE).write_text("\n".join(lines) + "\n")
        _ = (folder / SHELL_WAIT_GRANT).write_text(wire.encode_reply(self.reservation.grant))
        environment = {**os.environ, "BASH_ENV": str(SHELL_WAIT_SCRIPT), SHELL_WAIT_FOLDER: str(folder),
                       SHELL_WAIT_PYTHON: sys.executable}
        _ = environment.pop("SHELLOPTS", None)
        for descriptor in pass_fds:
            os.set_inheritable(descriptor, True)
        # Popen gives a program default SIGPIPE and SIGXFSZ; Bash cannot reset a signal that it starts with ignored.
        handlers = {number: signal.signal(number, signal.SIG_DFL) for number in (signal.SIGPIPE, signal.SIGXFSZ)}
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, cancellation.CANCELLATION_SIGNALS)
        try:
            # bash -s with BASH_ENV runs the wait file and keeps the queue_place.py command line.
            exec_bash_wait(argv, environment)
        except OSError as error:
            print(f"queue place: Bash wait not started ({error}); the wait stays in Python", file=sys.stderr)
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            for number, handler in handlers.items():
                _ = signal.signal(number, handler)
            for descriptor in pass_fds:
                os.set_inheritable(descriptor, False)
            (folder / SHELL_WAIT_STATE).unlink(missing_ok=True)
            (folder / SHELL_WAIT_GRANT).unlink(missing_ok=True)

    def popen(self, argv: Sequence[str], **popen_arguments: Unpack[PopenArguments]) -> subprocess.Popen[bytes]:
        if sys.platform != "linux":
            raise QueuePlaceRefused("a queued program requires Linux")
        if isinstance(self.program, StartedProgram):
            raise QueuePlaceRefused("a queue place can start only one program")
        if self.arguments and tuple(argv) != self.arguments:
            raise QueuePlaceRefused("the program arguments changed after the purpose decision")
        if not popen_arguments.get("start_new_session", True):
            raise QueuePlaceRefused("a queued program must start in its own process group")
        popen_arguments["start_new_session"] = True
        if isinstance(self.reservation, HeldReservation):
            environment = popen_arguments.get("env")
            popen_arguments["env"] = self.child_environment(os.environ if environment is None else environment)
        prefix: list[str] = []
        if self.purpose not in (ProgramPurpose.PROBE, ProgramPurpose.RUNNER) and os.environ.get("BUILDLOG_SCOPE") != "0":
            with redirect_stdout(sys.stderr):
                prefix = probe_scope_prefix()
            if not prefix:
                raise QueuePlaceRefused(
                    "the queued program requires a memory scope; set BUILDLOG_SCOPE=0 only for tests")
        holder_pid = os.getpid()
        holder_start = admission_records.process_start_time(holder_pid)
        if holder_start is None:
            raise QueuePlaceRefused("the queue place holder has no live process identity")
        record, command = self.program_command(argv, prefix, holder_pid, holder_start)
        with cancellation.defer_cleanup_signals():
            process = subprocess.Popen(command, **popen_arguments)
            stopped = threading.Event()
            tracking: ScopedProgram | ProgramTree = ScopedProgram()
            if not prefix:
                tracking = ProgramTree(process.pid)
                if self.purpose == ProgramPurpose.RUNNER:
                    tracking.adopter = wire.Owner(holder_pid, holder_start)
                start = admission_records.process_start_time(process.pid)
                if start is not None:
                    tracking.observed[process.pid] = start
            sampler = (UnmeasuredProbe() if self.purpose == ProgramPurpose.PROBE else
                       threading.Thread(target=self._sample, args=(tracking, stopped), daemon=True))
            self.program = StartedProgram(process, stopped, sampler, tracking, record)
            if isinstance(sampler, threading.Thread):
                cancellation.start_masked_thread(sampler)
            stop_at = math.inf
            while not record.exists():
                if process.poll() is not None and not record.exists():
                    raise QueuePlaceRefused("the program exited before it published its ownership")
                if stop_at == math.inf and cancellation.stop_is_pending():
                    stop_at = time.monotonic() + self.configuration.program_stop_seconds
                if time.monotonic() >= stop_at:
                    # The blocked signal can end this holder when the block ends, so stop the program first.
                    self.finish(failed=True)
                    raise QueuePlaceRefused("a stop came before the program published its ownership")
                time.sleep(self.configuration.program_sample_seconds)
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
        if not isinstance(self.program, StartedProgram):
            return
        program = self.program
        process = program.process

        def poll_program() -> int | None:
            status = process.poll()
            if status is not None and self.purpose == ProgramPurpose.RUNNER:
                # Cargo's Popen has its status. The CI front owns the adopted children.
                reap_exited_children()
            return status

        def leader() -> set[int]:
            return {process.pid} if poll_program() is None else set()

        try:
            completed = poll_program()
            if completed is not None and not failed:
                self.status = completed
            config = self.configuration
            if isinstance(tracking := program.tracking, ScopedProgram):
                stop_scoped_program(self.sidecar, leader, config)
            else:
                def live() -> dict[int, str]:
                    _ = poll_program()
                    return program_members(tracking, self.sidecar)

                stop_members(live, signal_tree, config)
            wait_for_leader(leader, config)
            if self.purpose == ProgramPurpose.RUNNER:
                reap_exited_children()
            program.record.unlink(missing_ok=True)
        except ProgramStillRuns as error:
            # The status and a stop in flight stay. The record stays, so a later start tries again.
            print(f"queue place: {error}", file=sys.stderr)
        finally:
            program.stopped.set()
            if isinstance(program.sampler, threading.Thread) and program.sampler.ident is not None:
                program.sampler.join(self.configuration.program_stop_seconds)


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


def local_context(local: wire.AdmitRequest) -> wire.LocalAdmissionContext:
    """The local part of a placement request: what a local grant admits."""
    return wire.LocalAdmissionContext(local.argv, local.cwd, local.sidecar, local.call, local.test_width,
                                      local.fresh_test, local.token_back_at, trace_sampling=local.trace_sampling,
                                      memory_kill_retry=local.memory_kill_retry)


PlacementEnd = wire.LocalPlacementGranted | wire.Assignment | wire.DispatchStatus | admission_client.LeftQueue


def refreshed_placement(request: wire.PlacementRequest, local: wire.LocalAdmissionContext) -> wire.PlacementRequest:
    """The request with a new estimate for its local part. A program profile stays; a step profile comes from argv."""
    profile = (request.profile if isinstance(request.profile, admission_records.ProgramProfile)
               else admission_records.INFER_FROM_ARGV)
    refreshed = admission_client.step_request(list(local.argv), local.cwd, wire.Owner(request.owner.pid, request.owner.start_time),
                                              request.since, local.sidecar, request.episode, profile, run=request.run)
    return replace(request, profile=refreshed.profile,
                   local=replace(local_context(refreshed), trace_sampling=local.trace_sampling, admit_only=local.admit_only))


def _stay() -> bool:
    return False


def wait_for_placement(request: wire.PlacementRequest, cancel_reason: str, *,
                       team_hint: admission_client.TeamRunsHint | admission_client.NoTeamRunsHint
                       = admission_client.NO_TEAM_RUNS_HINT,
                       leave: Callable[[], bool] = _stay) -> PlacementEnd:
    """Send the placement request until the queue gives it a machine or ends its episode.

    An expired estimate rebuilds the local part of the request with refreshed_placement. An answer that
    gives no machine, and an error, cancel the episode with cancel_reason. A first-step wait names the
    other waiting runs of its unit through team_hint. When leave gives True between checks, the wait
    cancels the episode and gives LeftQueue.
    """
    output = admission_client.WaitOutput(team_hint=team_hint)
    try:
        with admission_client.placement_acquisition(), output.placement_wait():
            while True:
                answer = admission_client.acquire_placement(request)
                if not isinstance(answer, wire.PlacementWait):
                    break
                output.placement_notices(answer, placement_events=False)
                if isinstance(answer.wait, wire.Wait):
                    output(answer.wait, since=answer.since)
                    cause = answer.wait.reason
                    if isinstance(cause, admission_records.HeadAdmissionStatus):
                        cause = cause.cause
                    if isinstance(request.local, wire.LocalAdmissionContext) and isinstance(cause, admission_records.EstimateExpired):
                        request = refreshed_placement(request, request.local)
                elif isinstance(answer.wait, wire.PlacementResourceWait):
                    output.resource_wait(answer.wait)
                time.sleep(admission_records.read_memory_config().waiting_pass_seconds)
                if leave():
                    answer = admission_client.LeftQueue()
                    break
        if isinstance(answer, (wire.Assignment, wire.LocalPlacementGranted)):
            output.placement_notices(answer, placement_events=False)
            output.finished(left=isinstance(answer, wire.Assignment))
            return answer
    except (admission_client.RunReplaced, admission_client.ReplacementRefused):
        # The newer run holds this place now, or this run never entered the line: no placement is left to cancel.
        raise
    except BaseException:
        _ = admission_client.cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, request.episode, request.owner,
                                                                   cancel_reason))
        raise
    _ = admission_client.cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, request.episode, request.owner,
                                                               cancel_reason))
    return answer


# List 2710: a caller waits for its placement with no Python process alive between checks.
# At each check, wait.sh sources queue_place_step.sh, which runs "queue_place.py place-once" when a new ask can help.
# A status other than 0 ends the wait.
WAIT_SCRIPT = Path(__file__).resolve().parents[1] / "lib/wait.sh"
PLACE_STEP_SCRIPT = Path(__file__).resolve().with_name("queue_place_step.sh")
PLACE_ONCE_PLACED = 10
PLACE_ONCE_LEFT = 75
PLACE_ONCE_REFUSED = 2


@dataclass(frozen=True)
class PlaceOnceFiles:
    """The files of one placement wait: the saved request, and the grant that ends the wait."""

    request: Path
    assignment: Path

    def _beside(self, suffix: str) -> Path:
        return self.assignment.with_name(self.assignment.name + suffix)

    @property
    def notice(self) -> Path:
        """The wait lines of the earlier checks."""
        return self._beside(".wait")

    @property
    def outage(self) -> Path:
        """The start and the last line time of an outage that an earlier check handed off."""
        return self._beside(".outage")

    @property
    def stopped(self) -> Path:
        """Present after a stop: no later check asks for a place."""
        return self._beside(".stopped")

    @property
    def refusal(self) -> Path:
        """The reason when the queue ends the placement with no machine."""
        return self._beside(".refused")

    def words(self) -> list[str]:
        return ["--request-file", str(self.request), "--assignment-file", str(self.assignment)]


def placement_wait_command(files: PlaceOnceFiles, request: wire.PlacementRequest, cancel_reason: str, finish: str, *,
                           team_hint: bool = False) -> list[str]:
    """Save the request and give the wait.sh command that places it. The caller replaces itself with it (exec).

    finish is the command that wait.sh runs at the end, with WAIT_END set: "step 10" after a grant. read_placement_end
    reads the result. A stop cancels the placement, and the wait ends with the stop.
    """
    atomic_file.write_text_atomic(files.request, wire.encode_request(request), new_file_mode=0o600)
    for path in (files.notice, files.outage, files.stopped, files.refusal):
        path.unlink(missing_ok=True)
    config = admission_records.read_memory_config()
    # The service keeps this line only for an episode with a safe file name.
    line_file = (str(store.root() / "admission/episodes" / request.episode)
                 if store.EPISODE_FILE_NAME.fullmatch(request.episode) else "")
    # As in verify.sh, half of the refresh time keeps the client known to the service.
    step = ["source", str(PLACE_STEP_SCRIPT), line_file, str(files.outage),
            str(config.policy.timing.estimate_refresh_seconds // 2)]
    place = [sys.executable, str(Path(__file__).resolve()), "place-once", *files.words(), "--cancel-reason", cancel_reason]
    return ["bash", str(WAIT_SCRIPT), "--interval", f"{config.waiting_pass_seconds:g}",
            "--step", shlex.join([*step, *place, *(["--team-hint"] if team_hint else [])]),
            "--on-stop", shlex.join([*place, "--stop"]), "--finish", finish]


def read_placement_end(files: PlaceOnceFiles, wait_end: str) -> PlacementEnd:
    """The end of a placement wait from its WAIT_END and its files."""
    if wait_end == f"step {PLACE_ONCE_PLACED}":
        return admission_client.read_assignment(files.assignment)
    if wait_end == f"step {PLACE_ONCE_REFUSED}" and files.refusal.exists():
        raise wire.AdmissionUnavailable(files.refusal.read_text().strip() or "the placement ended with no machine")
    return admission_client.LeftQueue()


def _placement_expired(request: wire.PlacementRequest, answer: wire.PlacementWait) -> bool:
    """True when only a new estimate moves the request on.

    Behind the head, the reply does not name an estimate that is older than the build history. The episode line
    then stays "waiting", and each check would ask again.
    """
    if not isinstance(answer.wait, wire.Wait):
        return False
    cause = answer.wait.reason
    if isinstance(cause, admission_records.HeadAdmissionStatus):
        cause = cause.cause
    if isinstance(cause, admission_records.EstimateExpired):
        return True
    profile = request.profile
    return (isinstance(profile, admission_records.StepProfile) and profile.step == "build"
            and profile.build_history_generation != admission_client.build_history_generation())


def _cancel_once(request: wire.PlacementRequest, reason: str) -> None:
    try:
        _ = admission_client.cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, request.episode, request.owner, reason))
    except wire.AdmissionUnavailable as error:
        print(f"placement cancel failed: {error.reason}", file=sys.stderr, flush=True)


def _ask_once(files: PlaceOnceFiles, request: wire.PlacementRequest) -> PlacementEnd | wire.PlacementWait:
    """Send the request, and send it again with a new estimate while only that moves it on."""
    answer = admission_client.acquire_placement(request)
    while (isinstance(answer, wire.PlacementWait) and isinstance(request.local, wire.LocalAdmissionContext)
           and _placement_expired(request, answer)):
        request = refreshed_placement(request, request.local)
        atomic_file.write_text_atomic(files.request, wire.encode_request(request), new_file_mode=0o600)
        answer = admission_client.acquire_placement(request)
    return answer


def place_once(files: PlaceOnceFiles, cancel_reason: str, *, team_hint: bool = False, stop: bool = False) -> int:
    """Send the saved request once. 0: the request waits. PLACE_ONCE_PLACED: the grant is in the assignment file.

    A refusal or the end of the placement cancels the episode with cancel_reason. stop cancels it at once,
    and every later check ends the wait with PLACE_ONCE_LEFT.
    """
    if files.stopped.exists():
        return PLACE_ONCE_LEFT
    request = wire.parse_request(files.request.read_text())
    if not isinstance(request, wire.PlacementRequest):
        raise ValueError("the request file holds no placement request")
    if stop:
        files.stopped.touch()
        _cancel_once(request, cancel_reason)
        return PLACE_ONCE_LEFT
    hint = (admission_client.TeamRunsHint(request.run) if team_hint and isinstance(request.run, wire.RunIdentity)
            else admission_client.NO_TEAM_RUNS_HINT)
    output = admission_client.WaitOutput(team_hint=hint)
    if (saved := admission_client.read_wait_notice(files.notice)) is not None:
        admission_client.resume_wait_output(output, saved)
    outage = files.outage.read_text().split() if files.outage.exists() else []
    since, noticed = (float(outage[0]), float(outage[1])) if len(outage) == 2 else (None, None)
    try:
        with admission_client.outage_hand_off(since, noticed), output.placement_wait():
            answer = admission_client.or_left_queue(lambda: _ask_once(files, request))
            files.outage.unlink(missing_ok=True)
            if isinstance(answer, wire.PlacementWait):
                output.placement_notices(answer, placement_events=False)
                if isinstance(answer.wait, wire.Wait):
                    output(answer.wait, since=answer.since)
                elif isinstance(answer.wait, wire.PlacementResourceWait):
                    output.resource_wait(answer.wait)
                if isinstance(answer.wait, (wire.Wait, wire.PlacementResourceWait)) or output.exclusion_line:
                    admission_client.save_wait_notice(files.notice, output, answer.wait,
                                                      admission_client.CLOCK.monotonic(), request.episode)
                elif saved is not None and saved.exclusion_line:
                    files.notice.unlink(missing_ok=True)
                return 0
            if isinstance(answer, (wire.Assignment, wire.LocalPlacementGranted)):
                output.placement_notices(answer, placement_events=False)
                output.finished(left=isinstance(answer, wire.Assignment))
                admission_client.write_assignment(files.assignment, answer)
                files.notice.unlink(missing_ok=True)
                return PLACE_ONCE_PLACED
    except admission_client.OutageHandOff as handed:
        atomic_file.write_text_atomic(files.outage, f"{handed.since:.6f} {handed.noticed:.6f}\n", new_file_mode=0o600)
        return 0
    except (admission_client.RunReplaced, admission_client.ReplacementRefused) as ended:
        # The newer run holds this place now, or this run never entered the line: no placement is left to cancel.
        _ = files.refusal.write_text(f"{ended}\n")
        return PLACE_ONCE_REFUSED
    except (wire.AdmissionUnavailable, OSError, ValueError) as error:
        _cancel_once(request, cancel_reason)
        _ = files.refusal.write_text(f"{error}\n")
        return PLACE_ONCE_REFUSED
    _cancel_once(request, cancel_reason)
    files.notice.unlink(missing_ok=True)
    if isinstance(answer, admission_client.LeftQueue):
        return PLACE_ONCE_LEFT
    reason = placement.placement_end_text(answer.reason, request.identity.gate_targets)
    _ = files.refusal.write_text(f"{reason or 'the placement ended with no machine'}\n")
    return PLACE_ONCE_REFUSED


class PlaceOnceArguments(argparse.Namespace):
    request_file: Path = Path()
    assignment_file: Path = Path()
    cancel_reason: str = ""
    team_hint: bool = False
    stop: bool = False


def place_once_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="queue_place.py place-once",
                                     description="Send a saved placement request once; wait.sh waits between checks.")
    _ = parser.add_argument("--request-file", type=Path, required=True)
    _ = parser.add_argument("--assignment-file", type=Path, required=True)
    _ = parser.add_argument("--cancel-reason", required=True)
    _ = parser.add_argument("--team-hint", action="store_true")
    _ = parser.add_argument("--stop", action="store_true")
    args = parser.parse_args(argv, namespace=PlaceOnceArguments())
    files = PlaceOnceFiles(args.request_file, args.assignment_file)
    try:
        return place_once(files, args.cancel_reason, team_hint=args.team_hint, stop=args.stop)
    except (OSError, ValueError) as error:
        print(f"placement check failed: {error}", file=sys.stderr, flush=True)
        _ = files.refusal.write_text(f"{error}\n")
        return PLACE_ONCE_REFUSED


def release_place(reservation: str, status: int, timing: wire.CleanupTiming,
                  ending: wire.ReleaseEnding = "result") -> wire.Ok | wire.Refused:
    """End a reservation with its holder's status. This is the one place that releases."""
    with cancellation.defer_cleanup_signals():
        return admission_client.release(reservation, status, timing, ending)


@dataclass
class HeldReservation:
    grant: wire.Admitted
    status: int = 1


# A process that execs scripts/lib/wait.sh keeps its grants: the queue knows the holder by pid and start time.
# This variable carries each grant with a resume key, and the resumed process adopts it instead of a new request.
HELD_GRANTS_ENV = "WAIT_HELD_GRANTS"
_held_grants: dict[str, wire.Admitted] = {}
_inherited_grants: dict[str, wire.Admitted] | None = None


def held_grants_value() -> str:
    """Name each grant held with a resume key for HELD_GRANTS_ENV."""
    return "\n".join(f"{key}\t{wire.encode_reply(grant)}" for key, grant in sorted(_held_grants.items()))


def _inherited_grant(key: str) -> wire.Admitted | None:
    global _inherited_grants
    if _inherited_grants is None:
        _inherited_grants = {}
        for line in os.environ.get(HELD_GRANTS_ENV, "").splitlines():
            name, _, text = line.partition("\t")
            grant = wire.parse_reply(text)
            if not isinstance(grant, wire.Admitted):
                raise QueuePlaceRefused(f"{HELD_GRANTS_ENV}: {name} is not an admission grant")
            _inherited_grants[name] = grant
    return _inherited_grants.pop(key, None)


@contextmanager
def held_reservation(request: QueueRequest, *,
                     before_check: Callable[[], None] = no_hold_wait,
                     resume_key: str = "") -> Generator[HeldReservation]:
    """Wait for admission, then release the grant with the holder's status.

    With a resume_key, a grant that this process held before it execed wait.sh is used again."""
    output = admission_client.WaitOutput()
    inherited = _inherited_grant(resume_key) if resume_key else None
    last_step: list[wire.AdmitRequest] = []
    if isinstance(request, RefreshedRequest):
        build_request = request.refresh

        def refresh() -> wire.AdmitRequest:
            last_step[:] = [build_request()]
            return last_step[0]

        request = RefreshedRequest(refresh)
    # service_admit sets the service estimate timing on the output.
    reply = inherited if inherited is not None else request_place(request, output, before_check=before_check)
    if isinstance(reply, wire.Refused):
        if reply.reason == WITHDRAWN_REASON and last_step:
            unit = last_step[0].identity.unit
            raise QueuePlaceRefused(admission_client.replaced_line(reply.reason, unit) or reply.reason)
        raise QueuePlaceRefused(reply.reason)
    if not isinstance(reply, wire.Admitted):
        raise QueuePlaceRefused("left the admission queue")
    held = HeldReservation(reply)
    if resume_key:
        _held_grants[resume_key] = reply
    try:
        output.finished()
        yield held
    finally:
        _ = _held_grants.pop(resume_key, None)
        _ = release_place(reply.reservation, held.status, reply.cleanup_timing)


@dataclass(frozen=True)
class PlaceSetup:
    """A queue place before its grant: its folder, its sidecar and the request for its reservation.

    request is None for a program that takes no reservation.
    """
    folder: Path
    sidecar: Path
    configuration: admission_records.MemoryConfig
    purpose: ProgramPurpose
    arguments: tuple[str, ...]
    request: Callable[[], wire.AdmitRequest] | None

    @contextmanager
    def place(self, grant: HeldReservation | UnreservedProgram) -> Generator[QueuePlace]:
        """Start the program in the place of the grant, and stop what is left of it at the end."""
        sample_path = (Path(grant.grant.max_path).with_suffix("") if isinstance(grant, HeldReservation)
                       else self.folder / "program")
        place = QueuePlace(sample_path, self.sidecar, configuration=self.configuration, purpose=self.purpose,
                           arguments=self.arguments, reservation=grant)
        failed = False
        try:
            yield place
        except BaseException as error:
            failed = True
            place.status = (128 + signal.SIGINT if isinstance(error, KeyboardInterrupt) else
                            error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1)
            raise
        finally:
            with cancellation.defer_cleanup_signals():
                place.finish(failed=failed)
                if isinstance(grant, HeldReservation):
                    grant.status = place.status


@contextmanager
def place_setup(program: str | Sequence[str], repo: Path, *, batch: bool = False,
                sizing: admission_records.HistoryPeakSizing | ConfiguredFirstPeak = CONFIGURED_FIRST_PEAK,
                trace_sampling: wire.TraceSampling = _SCOPE_TRACE_SAMPLING,
                row: ClaudeProgramRow | RepositoryProgramRow = CLAUDE_PROGRAM_ROW,
                cargo_folder: placement.CargoFolder | placement.NoCargoFolder = _NO_CARGO_FOLDER,
                ) -> Generator[PlaceSetup]:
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
            raise QueuePlaceRefused(
                f"{conf.path('build_admission')}: program_first_peak_gib.{name} is missing or invalid")
        estimate = admission_records.HistoryPeakSizing(first, admission_records.FirstProgramPeak(first), 0.0)
    cleanup_program_starts(config)
    cleanup_queue_place_folders()
    pid = os.getpid()
    if admission_records.process_start_time(pid) is None:
        raise QueuePlaceRefused("owner no longer exists")
    with queue_place_folder() as temporary:
        sidecar = temporary / "program.cgroup"
        atomic_file.atomic_sample(sidecar, "")
        request: Callable[[], wire.AdmitRequest] | None = None
        if purpose == ProgramPurpose.BATCH:
            assert not isinstance(estimate, ConfiguredFirstPeak)
            shown = row.repository if isinstance(row, RepositoryProgramRow) else str(Path.home() / ".claude")
            profile = (estimate if isinstance(estimate, admission_records.InferFromArgv) else
                       admission_records.ProgramProfile(name, shown, str(repo.resolve()), estimate))
            start = admission_records.process_start_time(pid)
            if start is None:
                raise QueuePlaceRefused("owner no longer exists")
            owner, episode, since = wire.Owner(pid, start), uuid.uuid4().hex, time.time()

            def refresh() -> wire.AdmitRequest:
                request = admission_client.step_request(
                    list(arguments) or [name], str(repo), owner, since, str(sidecar), episode, profile)
                if isinstance(row, RepositoryProgramRow):
                    request = replace(request, identity=replace(request.identity, verify=admission_records.NotVerifyCall()))
                if isinstance(cargo_folder, placement.CargoFolder):
                    # The request carries Cargo's resolved output path, including a path set by the environment.
                    argv = (*request.argv[:2], "--target-dir", str(cargo_folder.path), *request.argv[2:])
                    request = replace(request, argv=argv)
                return replace(request, trace_sampling=trace_sampling)
            request = refresh
        yield PlaceSetup(temporary, sidecar, config, purpose, arguments, request)


@contextmanager
def queue_place(program: str | Sequence[str], repo: Path, *, batch: bool = False,
                sizing: admission_records.HistoryPeakSizing | ConfiguredFirstPeak = CONFIGURED_FIRST_PEAK,
                before_check: Callable[[], None] = no_hold_wait,
                trace_sampling: wire.TraceSampling = _SCOPE_TRACE_SAMPLING,
                row: ClaudeProgramRow | RepositoryProgramRow = CLAUDE_PROGRAM_ROW,
                cargo_folder: placement.CargoFolder | placement.NoCargoFolder = _NO_CARGO_FOLDER
                ) -> Generator[QueuePlace]:
    """Wait for the reservation of the program in the queue, and hold it while the program runs."""
    # The reservation ends before its folder: the service can read the sidecar until release.
    with (place_setup(program, repo, batch=batch, sizing=sizing, trace_sampling=trace_sampling, row=row,
                      cargo_folder=cargo_folder) as setup,
          ExitStack() as reservation):
        grant: HeldReservation | UnreservedProgram = UnreservedProgram()
        if setup.request is not None:
            grant = reservation.enter_context(held_reservation(RefreshedRequest(setup.request), before_check=before_check))
        with setup.place(grant) as place:
            yield place


@contextmanager
def admitted_step(repo: Path, argv: Sequence[str]) -> Generator[QueuePlace]:
    """Hold a queue place for the step argv of the repository repo while the step runs.

    A step with no history takes the first peak of a Cargo build. The row shows the repository name.
    """
    try:
        first = step_estimator.memory_config().program_first_peaks.get("cargo")
    except conf.Unusable as error:
        raise QueuePlaceRefused(str(error)) from error
    if first is None:
        raise QueuePlaceRefused(f"{conf.path('build_admission')}: program_first_peak_gib.cargo is missing or invalid")
    sizing = admission_records.HistoryPeakSizing(first, admission_records.FirstProgramPeak(first), 0.0)
    row = RepositoryProgramRow(repository.repo_name(str(repo)) or repo.name)
    with queue_place(tuple(argv), repo, sizing=sizing, row=row) as place:
        yield place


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
# The scoped cargo route waits in Bash (List 2710): QueuePlace.wait_in_shell writes these files in the place folder.
SHELL_WAIT_SCRIPT = Path(__file__).resolve().with_name("queue_place_wait.sh")
SHELL_WAIT_STATE = "shell-wait.state"
SHELL_WAIT_GRANT = "shell-wait.grant"
SHELL_WAIT_FOLDER = "QUEUE_PLACE_WAIT"
SHELL_WAIT_PYTHON = "QUEUE_PLACE_PYTHON"
SHELL_WAIT_END = "--shell-wait-end"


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
    replaced = ""
    try:
        owner_start = admission_records.process_start_time(args.pid)
        if owner_start is None:
            print("memory admission check failed (owner no longer exists); step refused", file=sys.stderr)
            return 2
        owner, episode = wire.Owner(args.pid, owner_start), uuid.uuid4().hex
        since = args.since or admission_client.CLOCK.now()
        run = admission_client.parse_run_identity(os.environ.get("BUILDLOG_RUN", ""))
        step_argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        unit = ""

        def refresh() -> wire.AdmitRequest:
            nonlocal unit
            request = admission_client.step_request(step_argv, os.getcwd(), owner, since, args.sidecar, episode, run=run)
            unit = request.identity.unit
            return request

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
            if (line := admission_client.replaced_line(grant.reason, unit)) is not None:
                replaced = line
                print(line, file=sys.stderr)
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
                                    + f"BUILDLOG_MEM_OUTCOME={outcome}\n"
                                    + f"BUILDLOG_MEM_REPLACED={shlex.quote(replaced)}\n")
            except OSError:
                pass


WITHDRAW_USAGE = "usage: queue_place.py withdraw <run number>; the start message of the run shows the number"


def withdraw(argv: list[str]) -> int:
    """Remove a waiting run or a kept place of the caller's unit."""
    if len(argv) != 1:
        print(WITHDRAW_USAGE, file=sys.stderr)
        return 2
    try:
        run = typed_run_number(argv[0])
        unit = admission_client.step_identity("withdraw", os.getcwd()).unit
        if not unit:
            print("Refused: this folder belongs to no unit, so it has no runs to withdraw.", file=sys.stderr)
            return 2
        answer = admission_client.withdraw_run(run, unit)
    except (wire.AdmissionUnavailable, OSError, ValueError) as error:
        print(f"Refused: {error}.", file=sys.stderr)
        return 2
    if isinstance(answer, wire.Refused):
        print(f"Refused: {answer.reason}.", file=sys.stderr)
        return 2
    print(f"Withdrawn: run {argv[0]} of {unit} left the line.")
    return 0


def shell_wait_end(argv: Sequence[str]) -> int:
    """End a place that queue_place_wait.sh held: stop the scope, release the reservation, remove the folder.

    argv is FOLDER CHILD KIND VALUE. KIND is status (VALUE is the program status), stopped (VALUE is INT, HUP or
    TERM) or unstarted (the program ended before it published its ownership).
    """
    if len(argv) != 4 or not argv[1].isdecimal():
        print(f"usage: queue_place.py {SHELL_WAIT_END} FOLDER CHILD KIND VALUE", file=sys.stderr)
        return 2
    folder, child, kind, value = Path(argv[0]), int(argv[1]), argv[2], argv[3]
    status = 1
    if kind == "status" and value.isdecimal():
        status = int(value)
    elif kind == "stopped" and value in ("INT", "HUP", "TERM"):
        status = 128 + signal.Signals[f"SIG{value}"]
    elif kind == "unstarted":
        print("queue place: the program exited before it published its ownership", file=sys.stderr)
    grant: wire.Admitted | None = None
    try:
        reply = wire.parse_reply((folder / SHELL_WAIT_GRANT).read_text())
        grant = reply if isinstance(reply, wire.Admitted) else None
        config = step_estimator.memory_config()
        state = {key: shlex.split(text)[0] for key, _, text in
                 (line.partition("=") for line in (folder / SHELL_WAIT_STATE).read_text().splitlines())
                 if key in ("record", "sidecar")}
        with cancellation.defer_cleanup_signals():
            def leader() -> set[int]:
                return running_child(child) if child else set()

            stop_scoped_program(Path(state["sidecar"]), leader, config)
            wait_for_leader(leader, config)
            Path(state["record"]).unlink(missing_ok=True)
    except ProgramStillRuns as error:
        print(f"queue place: {error}", file=sys.stderr)
    except (OSError, ValueError, KeyError, IndexError, conf.Unusable) as error:
        print(f"queue place: {error}", file=sys.stderr)
        status = 1
    finally:
        with cancellation.defer_cleanup_signals():
            placed = folder / ADMIT_WAIT_ASSIGNMENT
            local = admission_client.read_assignment(placed) if grant is not None and placed.exists() else None
            if isinstance(local, wire.LocalPlacementGranted):
                close_local_grant(local, status)
            elif grant is not None:
                _ = release_place(grant.reservation, status, grant.cleanup_timing)
            _ = build_folders.remove_build_folder(folder)
    return status



# The scoped cargo route also waits for its grant in Bash (List 2710 phase 5). The service ends an AdmitRequest wait
# when its socket closes, so a check-once wait sends a natedev-only PlacementRequest: its waiter holds no socket.
ADMIT_WAIT_SCRIPT = Path(__file__).resolve().with_name("queue_place_admit.sh")
ADMIT_WAIT_ARGUMENTS = "admit-wait.arguments"
ADMIT_WAIT_REQUEST = "admit-wait.request"
ADMIT_WAIT_ASSIGNMENT = "admit-wait.assignment"
ADMIT_WAIT_RESUME = "--place-resume"
ADMIT_WAIT_CANCEL = "the cargo step left the queue"
CARGO_OUTPUT_LOCK_ENV = "CARGO_OUTPUT_LOCK_FD"


def admit_wait_files(folder: Path) -> PlaceOnceFiles:
    return PlaceOnceFiles(folder / ADMIT_WAIT_REQUEST, folder / ADMIT_WAIT_ASSIGNMENT)


def local_placement_request(local: wire.AdmitRequest, repo: Path) -> wire.PlacementRequest:
    """The placement request of a step that runs only on this machine, with the local part of local."""
    from scripts.build_queue import execution_identity
    from scripts.build_targets import target_config
    from scripts.direct import step_selection
    from scripts.mac_test import claim_state

    step = local.profile.step if isinstance(local.profile, admission_records.StepProfile) else "build"
    kind: placement.StepCommandKind = ("test" if step == "nextest" else "lint" if step in ("clippy", "mend-check")
                                       else step if step in placement.STEP_COMMAND_KINDS else "build")
    # The builder loads build_targets at the call, so this module does not import the Mac and copy modules.
    constraints = admission_client.placement_constraint_builder()(
        repo, "", kind, tuple(local.argv), claim_state.submitting_session(claim_state.CALLING_SESSION),
        execution_identity.SourceKeyUnavailable("a cargo step names no commit"), target_config.ANY_ELIGIBLE_TARGET,
        step_selection.ROUTED, writes_tree=False)
    candidates = tuple(item for item in constraints.candidates if item.destination.provider == "local")
    if not candidates:
        raise QueuePlaceRefused("build_targets.conf names no local target")
    owner = placement.SubmittingOwner(store.host_name(), local.owner.pid, local.owner.start_time)
    # The request is the check-once form of an admit: the queue gives it only this machine (L5641).
    return wire.PlacementRequest(local.episode, owner, local.since, local.profile,
                                 replace(constraints, candidates=candidates), identity=local.identity, run=local.run,
                                 local=replace(local_context(local), admit_only=True), plan=local.plan)


def exec_bash_wait(argv: Sequence[str], environment: Mapping[str, str]) -> None:
    """Replace this process with bash -s -- queue_place.py -- argv, which runs the BASH_ENV wait file.

    With a terminal on stdin and stderr, bash -s is interactive and reads no BASH_ENV (List 5800). So Bash
    gets /dev/null as stdin. A non-interactive Bash gives its background program /dev/null as stdin too, so
    a program sees the same stdin from a terminal as from an agent. An OSError restores stdin.
    """
    terminal = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    _ = os.dup2(null, 0)
    os.close(null)
    try:
        os.execvpe("bash", ["bash", "-s", "--", str(Path(__file__).resolve()), "--", *argv], environment)
    except OSError:
        _ = os.dup2(terminal, 0)
        raise
    finally:
        os.close(terminal)


def shell_route(argv: Sequence[str]) -> bool:
    """True when QueuePlace.wait_in_shell can take the run of argv: a scoped cargo step on Linux."""
    return (sys.platform == "linux" and bool(argv) and Path(argv[0]).name == "cargo"
            and os.environ.get("BUILDLOG_SCOPE") != "0" and program_purpose(argv) == ProgramPurpose.BATCH)


def wait_for_grant_in_shell(argv: Sequence[str], repo: Path, pass_fds: Sequence[int]) -> None:
    """Replace this process with wait.sh until the queue grants the place of argv (List 2710 phase 5).

    wait.sh runs place-once when a new ask can help, so no Python process stays during the wait. At the end it runs
    queue_place.py --place-resume, which starts the program as wait_in_shell does. Return with nothing sent
    when the shell wait cannot run; the caller then waits in Python.
    """
    if not shell_route(argv):
        return
    with redirect_stdout(sys.stderr):
        if not probe_scope_prefix():
            return
    with place_setup(argv, repo) as setup:
        if setup.request is None:
            return
        local = setup.request()
        request = local_placement_request(local, repo)
        files = admit_wait_files(setup.folder)
        resume = [sys.executable, str(Path(__file__).resolve()), ADMIT_WAIT_RESUME, str(setup.folder), "--", *argv]
        command = placement_wait_command(files, request, ADMIT_WAIT_CANCEL, shlex.join(resume))
        arguments = setup.folder / ADMIT_WAIT_ARGUMENTS
        _ = arguments.write_bytes(b"".join(word.encode() + b"\0" for word in command[2:]))
        environment = {**os.environ, "BASH_ENV": str(ADMIT_WAIT_SCRIPT), "QUEUE_PLACE_ADMIT": str(arguments),
                       "QUEUE_PLACE_WAIT_SH": str(WAIT_SCRIPT)}
        _ = environment.pop("SHELLOPTS", None)
        if pass_fds:
            environment[CARGO_OUTPUT_LOCK_ENV] = str(pass_fds[0])
        for descriptor in pass_fds:
            os.set_inheritable(descriptor, True)
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, cancellation.CANCELLATION_SIGNALS)
        try:
            # bash -s with BASH_ENV runs wait.sh and keeps the queue_place.py command line.
            exec_bash_wait(argv, environment)
        except OSError as error:
            print(f"queue place: Bash wait not started ({error}); the wait stays in Python", file=sys.stderr)
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            for descriptor in pass_fds:
                os.set_inheritable(descriptor, False)
            # The request was never sent: the episode has no waiter to cancel.


def _stop_like_the_signal(name: str) -> int:
    """End as the Python wait ended at this signal: with the default action of the signal."""
    number = signal.Signals[f"SIG{name}"]
    _ = signal.signal(number, signal.SIG_DFL)
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, (number,))
    os.kill(os.getpid(), number)
    return 128 + number


def resume_after_grant(argv: Sequence[str]) -> int:
    """Run the program of a grant that wait.sh waited for: queue_place.py --place-resume FOLDER -- PROGRAM..."""
    if len(argv) < 3 or argv[1] != "--":
        print(f"usage: queue_place.py {ADMIT_WAIT_RESUME} FOLDER -- PROGRAM...", file=sys.stderr)
        return 2
    folder, program = Path(argv[0]), list(argv[2:])
    files = admit_wait_files(folder)
    wait_end = os.environ.pop("WAIT_END", "")
    descriptor = os.environ.pop(CARGO_OUTPUT_LOCK_ENV, "")
    pass_fds = (int(descriptor),) if descriptor else ()
    for fd in pass_fds:
        os.set_inheritable(fd, False)
    try:
        if wait_end.startswith("stopped "):
            # The on-stop check cancelled the placement.
            _ = build_folders.remove_build_folder(folder)
            return _stop_like_the_signal(wait_end.removeprefix("stopped "))
        try:
            end = read_placement_end(files, wait_end)
        except (OSError, ValueError, wire.AdmissionUnavailable) as error:
            raise QueuePlaceRefused(str(error)) from error
        if not isinstance(end, wire.LocalPlacementGranted):
            raise QueuePlaceRefused("left the admission queue")
        return _run_local_grant(folder, program, end, pass_fds)
    except QueuePlaceRefused as error:
        return refused_status(error)
    finally:
        # A program that runs in Bash never comes back here (exec), and its shell end removes the folder.
        _ = build_folders.remove_build_folder(folder)


def _run_local_grant(folder: Path, program: list[str], granted: wire.LocalPlacementGranted,
                     pass_fds: Sequence[int]) -> int:
    """Start program in the place of granted. The shell end or the end of this call closes the grant."""
    held = HeldReservation(granted.grant)
    try:
        config = step_estimator.memory_config()
        setup = PlaceSetup(folder, folder / "program.cgroup", config, ProgramPurpose.BATCH, tuple(program), None)
        with setup.place(held) as place:
            place.wait_in_shell(program, pass_fds)
            return place.popen(program, pass_fds=pass_fds).wait()
    except (conf.Unusable, OSError, ValueError) as error:
        raise QueuePlaceRefused(str(error)) from error
    finally:
        close_local_grant(granted, held.status)


def close_local_grant(granted: wire.LocalPlacementGranted, status: int) -> None:
    """Release the grant with the program status and close its attempt."""
    with cancellation.defer_cleanup_signals():
        try:
            _ = admission_client.finish_local(granted, status)
        except wire.AdmissionUnavailable as error:
            print(f"queue place: {error.reason}", file=sys.stderr)

def main(argv: list[str] | None = None) -> int:
    """Run a program in its queue place, withdraw a waiting run, or serve a shell step's admit, launch or release."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["withdraw"]:
        return withdraw(argv[1:])
    if argv[:1] == ["place-once"]:
        return place_once_main(argv[1:])
    if argv[:1] == [SHELL_WAIT_END]:
        return shell_wait_end(argv[1:])
    if argv[:1] == [ADMIT_WAIT_RESUME]:
        return resume_after_grant(argv[1:])
    # A run that loaded queue_place.py before this change still calls these actions.
    if argv[:1] in (["--program-start"], ["--scope-start"]):
        return startup.main(argv)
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
        descriptor = os.environ.pop("CARGO_OUTPUT_LOCK_FD", "")
        pass_fds = (int(descriptor),) if descriptor else ()
        for fd in pass_fds:
            os.set_inheritable(fd, False)
        wait_for_grant_in_shell(argv, Path.cwd(), pass_fds)
        with queue_place(argv, Path.cwd()) as place:
            place.wait_in_shell(argv, pass_fds)
            return place.popen(argv, pass_fds=pass_fds).wait()
    except (QueuePlaceRefused, OSError, ValueError) as error:
        return refused_status(error)


if __name__ == "__main__":
    raise SystemExit(main())
