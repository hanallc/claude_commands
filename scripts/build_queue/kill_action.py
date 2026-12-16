"""Identify the runs that the Builds page can stop."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Generator, Iterable
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import signal
import time
from typing import Generic, TypeVar, cast, final

from scripts.agents import detached_run_process, detached_run_record, worker_lifecycle
from scripts.build_queue import admission_client, admission_records, execution_identity, placement
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.buildlog import store
from scripts.buildlog.parse import CARGO_BUILD_VERBS
from scripts.lib import conf, limit_stops, process_start, process_stop
from scripts.lib.build_steps import (
    GATE_STEPS,
    RECORDED_VERBS,
    VERIFY_VERBS,
    OtherCommand,
    StepNames,
    command_program,
    command_requires_own_stop,
    live_process_arguments,
    parse_command_program,
    read_step_names,
)
from scripts.lint import memory_admit
from scripts.production import staff


type NoticeRecipient = staff.StaffId


PATH = "/console/build-kill"
PROC = Path("/proc")
CARGO_PROGRAMS = frozenset({"cargo", "cargo-nextest", "cargo-tile-real"})
BUILD_STEPS = CARGO_BUILD_VERBS | {"cargo", "cargo-nextest", "fmt"}
# These programs own the stop of the commands below them.
OWN_STOP_PROGRAMS = frozenset({"validate_ci.sh", "ci_cargo_front.py", "gate.py"})
QUEUE_PLACE = "queue_place.py"


@dataclass(frozen=True)
class KillCandidate:
    """One current reservation that can have a verified stop route."""

    holder_pid: int
    holder_start: str
    row_pid: int
    row_start: str
    session: str
    step: str
    admitted_at: str

    @property
    def reference(self) -> str:
        fields = (self.holder_pid, self.holder_start, self.row_pid, self.row_start,
                  self.session, self.step, self.admitted_at)
        return sha256(json.dumps(fields).encode()).hexdigest()


@dataclass(frozen=True)
class VerifiedVerifyCall:
    """The verified lifetime of the detached Verify call."""

    row_pid: int
    row_start: str
    session: str

    @property
    def step(self) -> str:
        return "verify.sh"

    @property
    def reference(self) -> str:
        # Keep the reference of earlier saved Verify actions.
        fields = (self.row_pid, self.row_start, self.row_pid, self.row_start, self.session, self.step, "")
        return sha256(json.dumps(fields).encode()).hexdigest()


@dataclass(frozen=True)
class OutsideKillCandidate:
    row_pid: int
    row_start: str
    step: str

    @property
    def reference(self) -> str:
        return sha256(json.dumps(("outside", self.row_pid, self.row_start)).encode()).hexdigest()


@dataclass(frozen=True)
class NoKillCandidate:
    """The row cannot have a stop route."""


def candidate(step: admission_records.RunningStep, reservation: admission_records.Reservation,
              machine: str, *, ci: bool = False) -> KillCandidate | NoKillCandidate:
    """Use the recorded local process and caller, independent of the display label."""
    verify = isinstance(step.verify, admission_records.VerifyCall)
    if (machine != "natedev" or ci or step.ci_runner or step.mac_placement or not step.session_id
            or admission_records.execution_host(step, machine) != machine
            or not memory_admit.running_has_reservation(step)
            or not isinstance(step.measured, admission_records.MeasuredMemory)
            or isinstance(step.execution, execution_identity.ObservedExecution)
            and not isinstance(step.execution.identity, execution_identity.ProcessExecution)
            or not step.step.isprintable()
            or step.pid != reservation["pid"] or reservation["pid"] <= 1
            or not reservation["start_time"].isdecimal()
            or step.step in GATE_STEPS
            or isinstance(step.job, StepJob) and not (verify and step.job.step in VERIFY_VERBS)
            or step.step not in (BUILD_STEPS | RECORDED_VERBS if verify else BUILD_STEPS)):
        return NoKillCandidate()
    run = step.run
    row_pid, row_start = ((run.pid, run.start_time) if isinstance(run, LiveBuildRun)
                          else (reservation["pid"], reservation["start_time"]))
    return KillCandidate(reservation["pid"], reservation["start_time"], row_pid, row_start,
                         step.session_id, step.step, reservation["admitted_at"])


@dataclass(frozen=True)
class GateRunCandidate:
    """A run that stops by one TERM to a checked process (List 1010).

    It is a copies.py run with a gate.py or verify.sh child, or a verify.sh that a session shell started.
    """

    row_pid: int
    row_start: str
    session: str
    step: str

    @property
    def reference(self) -> str:
        return sha256(json.dumps(("gate-run", self.row_pid, self.row_start, self.session)).encode()).hexdigest()


def gate_candidate(step: admission_records.RunningStep, machine: str,
                   names: StepNames) -> GateRunCandidate | NoKillCandidate:
    """Use the copies.py run that owns a test run row; the row has no local process of its own."""
    run = step.owner_run if isinstance(step.owner_run, LiveBuildRun) else step.run
    if (machine != "natedev" or step.ci_runner or not step.session_id or step.step not in GATE_STEPS
            or not isinstance(run, LiveBuildRun) or run.pid <= 1 or not run.start_time.isdecimal()):
        return NoKillCandidate()
    # Name the job, such as "test all", and never the gate program (List 834).
    shown = names.shown(step.job.step if isinstance(step.job, StepJob) else step.step)
    return GateRunCandidate(run.pid, run.start_time, step.session_id, shown)


@dataclass(frozen=True)
class DetachedCommand:
    """A supervised command that owns the verified run slice."""

    record: Path
    group: int
    started: str
    supervisor: int
    supervisor_start: str
    run_slice: process_stop.RunSliceIdentity


@dataclass(frozen=True)
class NoStopRoute:
    """The run has no verified route for stopping its processes."""


_QueuedKill = TypeVar("_QueuedKill", bound=KillCandidate | VerifiedVerifyCall,
                      default=KillCandidate | VerifiedVerifyCall, covariant=True)


@dataclass(frozen=True)
class KillTarget(Generic[_QueuedKill]):
    candidate: _QueuedKill
    route: DetachedCommand
    recipient: NoticeRecipient
    starter: str
    recipient_name: str
    recipient_role: str
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


@dataclass(frozen=True)
class GateChild:
    """TERM goes to one checked process: gate.py settles its claim, or verify.sh stops its step.

    Under copies.py, copies.py then removes its copy and ends. A session verify.sh is itself the run.
    """

    pid: int
    start: str
    program: str = "gate.py"


@dataclass(frozen=True)
class GateKillTarget:
    candidate: GateRunCandidate
    route: GateChild
    recipient: NoticeRecipient
    starter: str
    recipient_name: str
    recipient_role: str
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


@dataclass(frozen=True)
class OutsideCommandTree:
    """Stop the row process and its descendants by pidfd."""


@dataclass(frozen=True)
class TreeKillTarget:
    """A queued Cargo step from a session shell. Kill stops its queue place process tree (List 1010 row e)."""

    candidate: KillCandidate
    route: OutsideCommandTree
    recipient: NoticeRecipient
    starter: str
    recipient_name: str
    recipient_role: str
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


@dataclass(frozen=True)
class OutsideKillTarget:
    candidate: OutsideKillCandidate
    route: DetachedCommand | OutsideCommandTree
    recipient: NoticeRecipient
    starter: str
    recipient_name: str
    recipient_role: str


type AnyKillTarget = KillTarget | OutsideKillTarget | GateKillTarget | TreeKillTarget


def remote_claims_for(target: AnyKillTarget) -> tuple[placement.ProviderClaimReference, ...]:
    return () if isinstance(target, OutsideKillTarget) else target.remote_claims


def notice_recipient(members: staff.StaffSnapshot, caller: staff.StaffRow) -> tuple[NoticeRecipient, str, str, str]:
    role = "unit director" if caller.kind == "unit" else caller.kind
    parent = members.parent_of(caller)
    starter = f"{caller.name}, a {role}"
    if caller.kind == "worker" and parent is not None:
        starter += f" of {parent.name}"
    return caller.id, starter, caller.name, role


@dataclass(frozen=True)
class OutsideProcessTree:
    """Read stop records saved before a verified boundary was required."""

    boot_id: str
    processes: tuple[process_stop.ProcessLifetime, ...]


def live(pid: int, started: str) -> bool:
    return process_start.proc_table_start(pid, PROC) == process_start.Started(started)


def program(pid: int, processes: dict[int, memory_admit.ProcessIdentity]) -> str:
    process = processes.get(pid)
    if process is None:
        return ""
    args = live_process_arguments(PROC / str(pid), process.start)
    return command_program(args) if isinstance(args, list) else ""


def process_allows_kill(pid: int) -> bool:
    started = process_start.proc_table_start(pid, PROC)
    if not isinstance(started, process_start.Started):
        return isinstance(started, (process_start.Gone, process_start.Zombie))
    arguments = live_process_arguments(PROC / str(pid), started.start)
    if isinstance(arguments, list) and arguments:
        return not command_requires_own_stop(arguments)
    # A process that ends during the read has no arguments; a second state read shows the end.
    return isinstance(process_start.proc_table_start(pid, PROC), (process_start.Gone, process_start.Zombie))


def gate_ancestor(pid: int, processes: dict[int, memory_admit.ProcessIdentity]) -> bool:
    while (process := processes.get(pid)) is not None:
        arguments = live_process_arguments(PROC / str(pid), process.start)
        if isinstance(arguments, list) and command_requires_own_stop(arguments):
            return True
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            break
        pid = process.parent
    return False


def slice_allows_kill(run_slice: process_stop.RunSliceIdentity) -> bool:
    directory = process_stop.CGROUP_ROOT / Path(run_slice["path"]).relative_to("/")
    try:
        identity = directory.stat()
        if (identity.st_dev, identity.st_ino) != (run_slice["device"], run_slice["inode"]):
            return False
        pending = [directory]
        while pending:
            group = pending.pop()
            if not all(process_allows_kill(int(pid)) for pid in (group / "cgroup.procs").read_text().split()):
                return False
            with os.scandir(group) as entries:
                pending.extend(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except (OSError, ValueError):
        return False
    return True


def in_run_slice(process: process_stop.ProcessLifetime, run_slice: process_stop.RunSliceIdentity) -> bool:
    try:
        with process_stop.pin_process(process):
            cgroup = (PROC / str(process.pid) / "cgroup").read_text()
            unit = next((Path(line[3:]).name for line in cgroup.splitlines() if line.startswith("0::/")), "")
            member_scope = process_stop.ScopeUnit(run_slice["unit"], unit)
            return (process_stop.command_slice(process.pid, member_scope) == run_slice
                    and live(process.pid, process.start))
    except (OSError, ValueError):
        return False


def in_detached_scope(pid: int) -> bool:
    scope = (PROC / str(pid) / "cgroup").read_text()
    return any("builds-detached.slice" in line.split("/") for line in scope.splitlines())


def outside_stop_route(
    run: OutsideKillCandidate, recipient: NoticeRecipient,
) -> DetachedCommand | OutsideCommandTree | NoStopRoute:
    """Select the stop path for the exact outside process."""
    if not process_stop.supported() or not live(run.row_pid, run.row_start):
        return NoStopRoute()
    try:
        processes = memory_admit.process_table(PROC)
        if gate_ancestor(run.row_pid, processes):
            return NoStopRoute()
        record = detached_record(run.row_pid)
        if isinstance(record, NoDetachedRecord):
            tree = memory_admit.process_tree({run.row_pid: run.row_start}, processes)
            if in_detached_scope(run.row_pid) or not tree or not all(map(process_allows_kill, tree)):
                return NoStopRoute()
            return OutsideCommandTree()
        if isinstance(record, UnreadableDetachedRecord):
            return NoStopRoute()
        path = record.path
        raw = worker_lifecycle.read_json_object(path)
        group = detached_run_record.command_group(path)
        run_slice = raw.get("command_slice")
        if (group is not None and raw.get("run_id") == path.stem and raw.get("staff_id") == recipient
                and raw.get("command_pid") == group.group and raw.get("completion_after_slice_cleanup") is True
                and isinstance(supervisor := raw.get("pid"), int) and supervisor > 1
                and isinstance(start := raw.get("supervisor_started"), str)
                and live(supervisor, start) and detached_run_process.supervisor_match(supervisor, path) is True
                and live(group.group, group.started) and process_stop.is_slice_identity(run_slice)
                and in_run_slice(process_stop.ProcessLifetime(run.row_pid, run.row_start), run_slice)
                and slice_allows_kill(run_slice)):
            return DetachedCommand(path, group.group, group.started, supervisor, start, run_slice)
    except (OSError, ValueError):
        pass
    return NoStopRoute()


def pidfd_live(descriptor: int) -> bool:
    ended = select.poll()
    ended.register(descriptor, select.POLLIN)
    return not ended.poll(0)


class OutsideBranchUnconfirmed(OSError):
    """A live process could not be verified as part of the command tree."""


class OutsidePauseRecoveryNeeded(OSError):
    """The server could not finish the outside pause cleanup."""


def outside_process_stopped(pid: int) -> bool:
    """Check that every thread is in a group stop."""
    try:
        threads = list((PROC / str(pid) / "task").iterdir())
        return bool(threads) and all(
            (thread / "stat").read_bytes().rpartition(b")")[2].split()[:1] == [b"T"] for thread in threads)
    except FileNotFoundError:
        return False


def resume_outside_process(descriptor: int) -> None:
    with suppress(ProcessLookupError):
        signal.pidfd_send_signal(descriptor, signal.SIGCONT)


def resume_outside_processes(descriptors: Iterable[int]) -> None:
    failure = None
    for descriptor in descriptors:
        try:
            resume_outside_process(descriptor)
        except OSError as error:
            failure = error
    if failure is not None:
        raise OutsidePauseRecoveryNeeded(str(failure)) from failure


@final
class OutsideTree:
    """Keep verified process identities through both stop phases."""

    def __init__(self, pins: ExitStack, root: process_stop.ProcessLifetime, descriptor: int,
                 save_pause: Callable[[tuple[process_stop.ProcessLifetime, ...]], None]) -> None:
        self.pins = pins
        self.root = root
        self.known = {root: descriptor}
        self.save_pause = save_pause

    def pin_child(self, parent: process_stop.ProcessLifetime, child: process_stop.ProcessLifetime) -> bool:
        try:
            with ExitStack() as pin:
                descriptor = pin.enter_context(process_stop.pin_process(child))
                fields = (PROC / str(child.pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                if (int(fields[1]) == parent.pid and fields[19] == child.start.encode("ascii")
                        and int(parent.start) <= int(child.start) and pidfd_live(descriptor)
                        and live(parent.pid, parent.start) and pidfd_live(self.known[parent])):
                    _ = self.pins.enter_context(pin.pop_all())
                    self.known[child] = descriptor
                    return True
        except (OSError, IndexError, ValueError):
            pass
        return False

    def require_branch_gone(self, child: process_stop.ProcessLifetime,
                            observed: dict[int, memory_admit.ProcessIdentity]) -> None:
        for pid in sorted(memory_admit.process_tree({child.pid: child.start}, observed)):
            process = process_stop.ProcessLifetime(pid, observed[pid].start)
            if process in self.known:
                continue
            state = process_start.proc_table_start(pid, PROC)
            if isinstance(state, process_start.Unreadable) or state == process_start.Started(process.start):
                raise OutsideBranchUnconfirmed(f"Cannot verify the process tree at pid {pid}.")

    def scan(self) -> set[process_stop.ProcessLifetime]:
        observed = memory_admit.process_table(PROC)
        children: dict[int, list[process_stop.ProcessLifetime]] = {}
        for pid, identity in observed.items():
            children.setdefault(identity.parent, []).append(process_stop.ProcessLifetime(pid, identity.start))
        pending = list(self.known)
        while pending:
            parent = pending.pop()
            current = observed.get(parent.pid)
            reused = current is not None and current.start != parent.start
            for child in children.get(parent.pid, ()):
                if child in self.known:
                    continue
                if not reused and self.pin_child(parent, child):
                    pending.append(child)
                else:
                    self.require_branch_gone(child, observed)
        return {process for process, descriptor in self.known.items() if pidfd_live(descriptor)}

    def check_stopped(self, process: process_stop.ProcessLifetime, deadline: float) -> bool:
        descriptor = self.known[process]
        while pidfd_live(descriptor):
            if outside_process_stopped(process.pid):
                arguments = live_process_arguments(PROC / str(process.pid), process.start)
                if not isinstance(arguments, list) or not arguments or command_requires_own_stop(arguments):
                    raise OutsideBranchUnconfirmed(f"Cannot stop the command tree at pid {process.pid}.")
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OutsideBranchUnconfirmed(f"PID {process.pid} did not reach a group stop.")
            time.sleep(min(remaining, 0.01))
        return False

    @contextmanager
    def paused(self, members: list[process_stop.ProcessLifetime]) -> Generator[None]:
        running = tuple(process for process in members if not outside_process_stopped(process.pid))
        if not running:
            yield
            return
        self.save_pause(running)
        paused: list[int] = []
        try:
            for process in running:
                descriptor = self.known[process]
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                    paused.append(descriptor)
            yield
        finally:
            resume_outside_processes(reversed(paused))
            self.save_pause(())

    def send(self, members: set[process_stop.ProcessLifetime], number: signal.Signals, grace: float) -> None:
        if not members:
            return
        if any(process.pid == os.getpid() for process in members):
            raise OutsideBranchUnconfirmed("The command tree includes the Builds server.")
        ordered = sorted(members, key=lambda process: (process == self.root, process.pid))
        with self.paused(ordered):
            deadline = time.monotonic() + grace
            checked = [process for process in ordered if self.check_stopped(process, deadline)]
            for process in checked:
                if pidfd_live(self.known[process]) and not outside_process_stopped(process.pid):
                    raise OutsideBranchUnconfirmed(f"PID {process.pid} did not stay stopped.")
            for process in checked:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(self.known[process], number)


def wait_outside_tree(tree: OutsideTree, sent: set[process_stop.ProcessLifetime],
                      number: signal.Signals, grace: float) -> set[process_stop.ProcessLifetime]:
    deadline = time.monotonic() + grace
    while members := tree.scan():
        # A member passed the check before its signal. A new check would race its exit.
        check_outside_members(members - sent)
        tree.send(members - sent, number, grace)
        sent.update(members)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return tree.scan()
        time.sleep(min(remaining, 0.1))
    return set()


def check_outside_members(members: set[process_stop.ProcessLifetime]) -> None:
    if not all(process_allows_kill(process.pid) for process in members):
        raise OutsideBranchUnconfirmed("The command tree contains gate work or an unreadable command.")


@dataclass(frozen=True)
class OutsideTreeEmpty:
    """The last scan confirmed that the observed tree is empty."""


@dataclass(frozen=True)
class OutsideIdentityUnconfirmed:
    reason: str


@dataclass(frozen=True)
class OutsideProcessSurvived:
    pid: int


def stop_outside_tree(
    run: OutsideKillCandidate, *,
    save_pause: Callable[[tuple[process_stop.ProcessLifetime, ...]], None] = lambda _members: None,
) -> OutsideTreeEmpty | OutsideIdentityUnconfirmed | OutsideProcessSurvived:
    settings = conf.read("shutdown")
    grace = float(settings.text("stop_grace_seconds"))
    kill_grace = float(settings.text("kill_grace_seconds"))
    root = process_stop.ProcessLifetime(run.row_pid, run.row_start)
    try:
        with ExitStack() as pins:
            descriptor = pins.enter_context(process_stop.pin_process(root))
            tree = OutsideTree(pins, root, descriptor, save_pause)
            members = tree.scan()
            if root not in members or not live(root.pid, root.start):
                return OutsideIdentityUnconfirmed("The command ended before the tree could be checked.")
            check_outside_members(members)
            tree.send(members, signal.SIGTERM, grace)
            remaining = wait_outside_tree(tree, members, signal.SIGTERM, grace)
            if remaining:
                limit_stops.record(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), grace,
                                   f"{run.step} command (pid {run.row_pid}) still ran after SIGTERM")
                remaining = wait_outside_tree(tree, set(), signal.SIGKILL, kill_grace)
    except OutsideBranchUnconfirmed as error:
        return OutsideIdentityUnconfirmed(str(error))
    except ProcessLookupError:
        return OutsideIdentityUnconfirmed("The command PID changed before the stop.")
    except OutsidePauseRecoveryNeeded:
        raise
    except OSError as error:
        return OutsideIdentityUnconfirmed(str(error))
    if remaining:
        return OutsideProcessSurvived(min(process.pid for process in remaining))
    return OutsideTreeEmpty()


@dataclass(frozen=True)
class DetachedRecordPath:
    path: Path


@dataclass(frozen=True)
class NoDetachedRecord:
    """The process has no detached record in its environment."""


@dataclass(frozen=True)
class UnreadableDetachedRecord:
    """The environment or its detached record path could not be read."""


def detached_record(pid: int) -> DetachedRecordPath | NoDetachedRecord | UnreadableDetachedRecord:
    try:
        environment = (PROC / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return UnreadableDetachedRecord()
    for field in environment:
        if field.startswith(b"UNIT_DETACHED_RECORD="):
            path = Path(os.fsdecode(field.partition(b"=")[2]))
            if not path.is_absolute() or path.parent.name != worker_lifecycle.DETACHED_RUNS_DIR:
                return UnreadableDetachedRecord()
            return DetachedRecordPath(path)
    return NoDetachedRecord()


def detached_leader(path: Path, pid: int, recipient: NoticeRecipient,
                    processes: dict[int, memory_admit.ProcessIdentity], *, verify: bool) -> DetachedCommand | NoStopRoute:
    raw = worker_lifecycle.read_json_object(path)
    if raw.get("completion_after_slice_cleanup") is not True:
        raise ValueError("The detached run has no slice completion contract")
    group = detached_run_record.command_group(path)
    run_slice = raw.get("command_slice")
    process = processes[pid]
    if (process_stop.is_slice_identity(run_slice) and raw.get("run_id") == path.stem
            and group is not None and group.group == pid and group.started == process.start
            and raw.get("command_pid") == pid and raw.get("staff_id") == recipient
            and isinstance(supervisor := raw.get("pid"), int) and supervisor == process.parent
            and isinstance(start := raw.get("supervisor_started"), str)
            and live(supervisor, start)
            and detached_run_process.supervisor_match(supervisor, path) is True
            and detached_build(raw.get("command"), program(pid, processes), verify=verify)):
        return DetachedCommand(path, pid, group.started, supervisor, start, run_slice)
    return NoStopRoute()


def detached_command(run: KillCandidate, recipient: NoticeRecipient,
                     processes: dict[int, memory_admit.ProcessIdentity],
                     descendants: set[int]) -> DetachedCommand | NoStopRoute:
    pid = run.holder_pid
    while pid in processes:
        parent = processes[pid].parent
        try:
            record = detached_record(pid)
            if isinstance(record, UnreadableDetachedRecord):
                return NoStopRoute()
            if isinstance(record, DetachedRecordPath):
                route = detached_leader(record.path, pid, recipient, processes, verify=False)
                if isinstance(route, DetachedCommand) and all(in_group(child, pid) for child in descendants):
                    if (in_run_slice(process_stop.ProcessLifetime(run.holder_pid, run.holder_start), route.run_slice)
                            and slice_allows_kill(route.run_slice)):
                        return route
                    return NoStopRoute()
        except (OSError, ValueError):
            return NoStopRoute()
        if parent not in processes or int(processes[parent].start) > int(processes[pid].start):
            break
        pid = parent
    return NoStopRoute()


def detached_build(command: object, leader: str, *, verify: bool) -> bool:
    if not isinstance(command, list):
        return False
    arguments = cast(list[object], command)
    if not all(isinstance(value, str) for value in arguments):
        return False
    recorded = command_program(cast(list[str], arguments))
    if verify:
        return recorded == leader == "verify.sh"
    return recorded in CARGO_PROGRAMS | {"lint"} and leader in (recorded, "systemd-run")


def in_group(pid: int, group: int) -> bool:
    try:
        return os.getpgid(pid) == group
    except ProcessLookupError:
        return False


def verify_leader_route(pid: int, recipient: NoticeRecipient,
                        processes: dict[int, memory_admit.ProcessIdentity]) -> DetachedCommand | NoStopRoute:
    try:
        record = detached_record(pid)
        if isinstance(record, DetachedRecordPath):
            route = detached_leader(record.path, pid, recipient, processes, verify=True)
            if (isinstance(route, DetachedCommand)
                    and in_run_slice(process_stop.ProcessLifetime(pid, route.started), route.run_slice)
                    and slice_allows_kill(route.run_slice)):
                return route
    except (OSError, ValueError):
        pass
    return NoStopRoute()


def verify_call_route(run: VerifiedVerifyCall, recipient: NoticeRecipient,
                      processes: dict[int, memory_admit.ProcessIdentity]) -> DetachedCommand | NoStopRoute:
    process = processes.get(run.row_pid)
    if (not process_stop.supported() or process is None or process.start != run.row_start
            or gate_ancestor(run.row_pid, processes)):
        return NoStopRoute()
    return verify_leader_route(run.row_pid, recipient, processes)


def stop_route(run: KillCandidate, recipient: NoticeRecipient,
               processes: dict[int, memory_admit.ProcessIdentity]) -> DetachedCommand | NoStopRoute:
    """Require a dedicated stop boundary for the whole command."""
    if not process_stop.supported():
        return NoStopRoute()
    if not live(run.holder_pid, run.holder_start) or not live(run.row_pid, run.row_start):
        return NoStopRoute()
    row_tree = memory_admit.process_tree({run.row_pid: run.row_start}, processes)
    if run.holder_pid not in row_tree or gate_ancestor(run.holder_pid, processes):
        return NoStopRoute()
    ancestor = run.holder_pid
    verify_ancestors: list[int] = []
    while ancestor in processes:
        command = program(ancestor, processes)
        if command in OWN_STOP_PROGRAMS:
            return NoStopRoute()
        if command == "verify.sh":
            verify_ancestors.append(ancestor)
        parent = processes[ancestor].parent
        if parent not in processes or int(processes[parent].start) > int(processes[ancestor].start):
            break
        ancestor = parent
    for verify_leader in verify_ancestors:
        route = verify_leader_route(verify_leader, recipient, processes)
        if (isinstance(route, DetachedCommand)
                and in_run_slice(process_stop.ProcessLifetime(run.holder_pid, run.holder_start), route.run_slice)):
            return route
    return NoStopRoute() if verify_ancestors else detached_command(run, recipient, processes, row_tree)


def session_cargo_route(run: KillCandidate,
                        processes: dict[int, memory_admit.ProcessIdentity]) -> OutsideCommandTree | NoStopRoute:
    """A Cargo step that a session shell started stops as one pidfd process tree (List 1010 row e).

    The cargo wrapper becomes queue_place.py, which holds the queue place. Cargo and its compilers are its tree.
    """
    holder = run.holder_pid
    if (not process_stop.supported() or not live(holder, run.holder_start)
            or program(holder, processes) != QUEUE_PLACE):
        return NoStopRoute()
    ancestor = holder
    while (process := processes.get(ancestor)) is not None:
        if program(ancestor, processes) in OWN_STOP_PROGRAMS | {"verify.sh", "copies.py"}:
            return NoStopRoute()
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            break
        ancestor = process.parent
    try:
        if (gate_ancestor(holder, processes) or in_detached_scope(holder)
                or not isinstance(detached_record(holder), NoDetachedRecord)):
            return NoStopRoute()
    except (OSError, ValueError):
        return NoStopRoute()
    tree = memory_admit.process_tree({holder: run.holder_start}, processes)
    return OutsideCommandTree() if tree and all(map(process_allows_kill, tree)) else NoStopRoute()


def session_caller(members: staff.StaffSnapshot, session: str) -> staff.StaffRow | None:
    """The one staff row of the session. No row, or more than one, means no recipient and no Kill."""
    caller = members.by_current_session(session)
    return caller if caller is not None and sum(row.current_session == session for row in members.rows) == 1 else None


def session_cargo_target(run: KillCandidate, members: staff.StaffSnapshot,
                         processes: dict[int, memory_admit.ProcessIdentity]) -> TreeKillTarget | NoStopRoute:
    caller = session_caller(members, run.session)
    if caller is None:
        return NoStopRoute()
    route = session_cargo_route(run, processes)
    return route if isinstance(route, NoStopRoute) else TreeKillTarget(run, route, *notice_recipient(members, caller))


def resolved_target(run: KillCandidate | VerifiedVerifyCall, members: staff.StaffSnapshot,
                    processes: dict[int, memory_admit.ProcessIdentity]) -> KillTarget | NoStopRoute:
    caller = session_caller(members, run.session)
    if caller is None:
        return NoStopRoute()
    route = (verify_call_route(run, caller.id, processes) if isinstance(run, VerifiedVerifyCall)
             else stop_route(run, caller.id, processes))
    if isinstance(route, NoStopRoute):
        return route
    if isinstance(run, KillCandidate) and program(route.group, processes) == "verify.sh":
        run = VerifiedVerifyCall(route.group, route.started, run.session)
    return KillTarget(run, route, *notice_recipient(members, caller))


def detached_watcher(pid: int, processes: dict[int, memory_admit.ProcessIdentity]) -> bool:
    """Recognize the gate shell that a live legacy detached run left under copies.py."""
    process = processes.get(pid)
    if process is None:
        return False
    arguments = live_process_arguments(PROC / str(pid), process.start)
    if not isinstance(arguments, list) or arguments[:2] != ["/bin/sh", "-c"] or len(arguments) < 6:
        return False
    return (arguments[3] == "detached-command" and Path(arguments[5]).name == "detached_runs.py"
            and arguments[2].startswith("read -r ready || exit 125; watcher_python=$1 watcher_script=$2;"))


def gate_child_route(run: GateRunCandidate, processes: dict[int, memory_admit.ProcessIdentity],
                     child: str = "gate.py") -> GateChild | NoStopRoute:
    """Find the only command child of the recorded run or its gate step supervisor."""
    if not process_stop.supported() or not live(run.row_pid, run.row_start):
        return NoStopRoute()
    if program(run.row_pid, processes) != "copies.py":
        return NoStopRoute()
    children = [pid for pid, process in processes.items()
                if process.parent == run.row_pid and int(process.start) >= int(run.row_start)
                and not detached_watcher(pid, processes)]
    if len(children) != 1:
        return NoStopRoute()
    pid = children[0]
    name = program(pid, processes)
    if name == child:
        return GateChild(pid, processes[pid].start, child)
    if name != "verify_wait_child.sh" or not gate_step_supervisor(run, pid, processes[pid].start, child):
        return NoStopRoute()
    command = [member for member, process in processes.items()
               if process.parent == pid and int(process.start) >= int(processes[pid].start)]
    if len(command) != 1 or program(command[0], processes) != child:
        return NoStopRoute()
    return GateChild(command[0], processes[command[0]].start, child)


def gate_step_supervisor(run: GateRunCandidate, pid: int, start: str, child: str = "gate.py") -> bool:
    """Check for the shared step supervisor from the copies.py script tree."""
    owner_args = live_process_arguments(PROC / str(run.row_pid), run.row_start)
    child_args = live_process_arguments(PROC / str(pid), start)
    if not isinstance(owner_args, list) or not isinstance(child_args, list):
        return False
    owner = parse_command_program(owner_args, keep_path=True)
    command = parse_command_program(child_args, keep_path=True)
    if isinstance(owner, OtherCommand) or isinstance(command, OtherCommand):
        return False
    owner_path = Path(owner[0])
    if not owner_path.is_absolute():
        return False
    supervisor = owner_path.parent.parent / "direct" / "verify_wait_child.sh"
    script, arguments = command
    if arguments and arguments[0] == "--watch-owner":
        if tuple(arguments[1:3]) != (str(run.row_pid), run.row_start):
            return False
        arguments = arguments[3:]
    elif child != "gate.py":
        return False
    return (owner_path.name == "copies.py" and script == str(supervisor)
            and len(arguments) >= 5 and arguments[1] in ("0", "1")
            and all(word.isdecimal() for word in arguments[2:4]) and command_program(arguments[4:]) == child)


def gate_target(run: GateRunCandidate, members: staff.StaffSnapshot,
                processes: dict[int, memory_admit.ProcessIdentity], child: str = "gate.py") -> GateKillTarget | NoStopRoute:
    caller = session_caller(members, run.session)
    if caller is None:
        return NoStopRoute()
    route = gate_child_route(run, processes, child)
    if isinstance(route, NoStopRoute):
        return route
    return GateKillTarget(run, route, *notice_recipient(members, caller))


def copies_verify_target(run: KillCandidate, members: staff.StaffSnapshot,
                         processes: dict[int, memory_admit.ProcessIdentity]) -> GateKillTarget | NoStopRoute:
    """A Verify call that copies.py runs stops through that copies.py run (List 1010 row d).

    The nearest verify.sh above the step holder must be the one checked child of a live copies.py run.
    """
    if not live(run.holder_pid, run.holder_start):
        return NoStopRoute()
    pid = run.holder_pid
    while (process := processes.get(pid)) is not None:
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            return NoStopRoute()
        if program(pid, processes) == "verify.sh":
            owner = process.parent
            if program(owner, processes) == "verify_wait_child.sh":
                owner, parent = parent.parent, processes.get(parent.parent)
                if parent is None:
                    return NoStopRoute()
            copies = GateRunCandidate(owner, parent.start, run.session, "verify.sh")
            target = gate_target(copies, members, processes, "verify.sh")
            return target if isinstance(target, GateKillTarget) and target.route.pid == pid else NoStopRoute()
        pid = process.parent
    return NoStopRoute()


def session_verify_target(run: KillCandidate, members: staff.StaffSnapshot,
                          processes: dict[int, memory_admit.ProcessIdentity]) -> GateKillTarget | NoStopRoute:
    """A Verify call that a session shell started stops by one TERM to its top verify.sh (List 1010 row b).

    verify.sh stops its step on TERM and ends; the row shows Stopped when that verify.sh ends.
    """
    return verify_leader_target(run.holder_pid, run.holder_start, run.session, members, processes)


def verify_leader_target(pid: int, started: str, session: str, members: staff.StaffSnapshot,
                         processes: dict[int, memory_admit.ProcessIdentity]) -> GateKillTarget | NoStopRoute:
    """Find the top verify.sh at or above the process, with no other stop owner above it."""
    caller = session_caller(members, session)
    if caller is None or not process_stop.supported() or not live(pid, started):
        return NoStopRoute()
    leader = 0
    while (process := processes.get(pid)) is not None:
        command = program(pid, processes)
        if command in OWN_STOP_PROGRAMS | {"copies.py"}:
            return NoStopRoute()
        if command == "verify.sh":
            leader = pid
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            break
        pid = process.parent
    if not leader:
        return NoStopRoute()
    start = processes[leader].start
    try:
        if (gate_ancestor(leader, processes) or in_detached_scope(leader)
                or not isinstance(detached_record(leader), NoDetachedRecord)):
            return NoStopRoute()
    except (OSError, ValueError):
        return NoStopRoute()
    return GateKillTarget(GateRunCandidate(leader, start, session, "verify.sh"),
                          GateChild(leader, start, "verify.sh"), *notice_recipient(members, caller))


def staff_session(members: staff.StaffSnapshot, staff_id: str) -> str:
    """The current session of the staff row, or an empty text when the row is unknown."""
    row = next((row for row in members.rows if row.id == staff_id), None)
    return row.current_session if row is not None and row.current_session else ""


def verify_owner_target(run: LiveBuildRun, session: str, members: staff.StaffSnapshot,
                        processes: dict[int, memory_admit.ProcessIdentity],
                        ) -> KillTarget | GateKillTarget | TreeKillTarget | NoStopRoute:
    """Find the stop route from verify.sh when the call has no local step holder."""
    if not session or program(run.pid, processes) != "verify.sh":
        return NoStopRoute()
    return queued_target(KillCandidate(run.pid, run.start_time, run.pid, run.start_time, session, "verify.sh", ""),
                         members, processes)


@dataclass(frozen=True)
class RemoteVerifyOwner:
    """The local Verify owner and the claim of its remote step."""

    run: LiveBuildRun
    session: str
    claim: placement.ProviderClaimReference


@dataclass(frozen=True)
class NoRemoteVerifyOwner:
    """The row has no verified owner and claim for a remote Verify stop."""


def remote_verify_owner(step: admission_records.RunningStep, machine: str) -> RemoteVerifyOwner | NoRemoteVerifyOwner:
    """Use the local Verify owner that stops its Mac or Hana GPU step on TERM."""
    claim = step.remote_claim
    if (machine == "natedev" and step.started_at > 0
            and isinstance(claim, placement.ProviderClaimReference)
            and claim.target == step.assignment_target
            and (claim.target, claim.provider) in (("hana-gpu", "ssh"), ("mac", "mac"))
            and claim.episode and claim.attempt and claim.claim_id
            and isinstance(step.measured, admission_records.RemoteMemoryUnavailable)
            and isinstance(step.verify, admission_records.VerifyCall)
            and isinstance(step.owner_run, LiveBuildRun) and not step.ci_runner and step.session_id):
        return RemoteVerifyOwner(step.owner_run, step.session_id, claim)
    return NoRemoteVerifyOwner()


def queued_target(run: KillCandidate, members: staff.StaffSnapshot, processes: dict[int, memory_admit.ProcessIdentity],
                  ) -> KillTarget | GateKillTarget | TreeKillTarget | NoStopRoute:
    """Pick the stop route of one queued row (List 1010).

    The order is: the detached record, the copies.py run, the session Cargo tree, then the session Verify leader.
    """
    target: KillTarget | GateKillTarget | TreeKillTarget | NoStopRoute = resolved_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = copies_verify_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = session_cargo_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = session_verify_target(run, members, processes)
    return target


def live_gate_targets() -> dict[str, GateKillTarget]:
    machine = store.host_name()
    if machine != "natedev":
        return {}
    return gate_targets((entry.step for entry in admission_client.view().explanation.running), machine,
                        staff.snapshot, lambda: memory_admit.process_table(PROC))


def gate_targets(steps: Iterable[admission_records.RunningStep], machine: str,
                 read_members: Callable[[], staff.StaffSnapshot],
                 read_processes: Callable[[], dict[int, memory_admit.ProcessIdentity]]) -> dict[str, GateKillTarget]:
    """Resolve each test run row once; the staff and process reads happen only when a row is a candidate."""
    names = read_step_names()
    candidates: dict[str, GateRunCandidate] = {}
    for step in steps:
        run = gate_candidate(step, machine, names)
        if isinstance(run, GateRunCandidate):
            _ = candidates.setdefault(run.reference, run)
    if not candidates:
        return {}
    members = read_members()
    processes = read_processes()
    result: dict[str, GateKillTarget] = {}
    for reference, run in candidates.items():
        target = gate_target(run, members, processes)
        if isinstance(target, GateKillTarget):
            result[reference] = target
    return result


def live_targets() -> dict[str, KillTarget | GateKillTarget | TreeKillTarget]:
    machine = store.host_name()
    if machine != "natedev":
        return {}
    reading = admission_client.view()
    explanation = reading.explanation
    steps = (entry.step for entry in explanation.running if memory_admit.running_has_reservation(entry.step))
    candidates = [run for step, reservation in zip(steps, explanation.decided_from.reservations, strict=True)
                  if isinstance(run := candidate(step, reservation, machine), KillCandidate)]
    verify_owners = [owner for entry in explanation.running
                     if isinstance(owner := remote_verify_owner(entry.step, machine), RemoteVerifyOwner)]
    between = between_steps_runs(explanation)
    if not candidates and not between and not verify_owners:
        return {}
    members = staff.snapshot()
    counts = Counter(run.reference for run in candidates)
    processes = memory_admit.process_table(PROC)
    result: dict[str, KillTarget | GateKillTarget | TreeKillTarget] = {}
    for run in candidates:
        if counts[run.reference] != 1:
            continue
        target = queued_target(run, members, processes)
        if not isinstance(target, NoStopRoute):
            result[target.candidate.reference] = target
    for build_run, staff_id in between:
        session = staff_session(members, staff_id)
        target = verify_owner_target(build_run, session, members, processes)
        if not isinstance(target, NoStopRoute):
            _ = result.setdefault(target.candidate.reference, target)
    for owner in dict.fromkeys(verify_owners):
        target = verify_owner_target(owner.run, owner.session, members, processes)
        if not isinstance(target, NoStopRoute):
            reference = target.candidate.reference
            previous = result.get(reference, target)
            claims = tuple(sorted({*previous.remote_claims, owner.claim},
                                  key=lambda claim: (claim.target, claim.episode, claim.attempt, claim.claim_id)))
            result[reference] = replace(target, remote_claims=claims)
    return result


def between_steps_runs(explanation: admission_records.QueueExplanation) -> list[tuple[LiveBuildRun, str]]:
    """Each run that holds its memory between steps, with the staff row of its last step (List 1010 row f).

    These are the hold rows of the Running table.
    """
    runs: list[tuple[LiveBuildRun, str]] = []
    for state in explanation.decided_from.slots:
        if not memory_admit.slot_in_force(state, explanation.now):
            continue
        slot = memory_admit.between_steps(state)
        if isinstance(slot.identity, admission_records.EndedStepFacts) and isinstance(slot.identity.staff_id, str):
            runs.append((slot.run, slot.identity.staff_id))
    return runs


def current_verify_target(run: VerifiedVerifyCall) -> KillTarget | NoStopRoute:
    return resolved_target(run, staff.snapshot(), memory_admit.process_table(PROC))
