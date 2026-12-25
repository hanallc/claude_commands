"""Verify and stop the run behind a Builds row."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from functools import cached_property
import fcntl
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Generic, Literal, NotRequired, TypeVar, TypedDict, cast, final

from scripts.build_targets.execution_transport import is_box_target
from scripts.agents.detached_run_record import stop_committed
from scripts.agents import detached_run_process, detached_runs, worker_lifecycle
from scripts.alerts import switch
from scripts.aws_target import gpu_trial_records
from scripts.build_queue import admission_client, admission_records, admission_wire, execution_identity
from scripts.build_queue import ci_runs, placement, queue_view
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.buildlog import ci, store
from scripts.buildlog.parse import CARGO_BUILD_VERBS
from scripts.lib import atomic_file, boot_identity, conf, limit_stops, process_start, process_stop, waits
from scripts.lib.build_steps import (GATE_STEPS, RECORDED_VERBS, VERIFY_VERBS, OtherCommand, StepNames, command_program,
                                     live_process_arguments, parse_command_program, read_step_names)
from scripts.lib.user_zone import user_zone
from scripts.lint import memory_admit
from scripts.mac_test import claim_state
from scripts.message import send_budget, session_send
from scripts.production import land_runs, staff
from scripts.production.development_roles import base_kind


PATH = "/console/build-kill"
PROC = Path("/proc")
CARGO_PROGRAMS = frozenset({"cargo", "cargo-nextest", "cargo-tile-real"})
RECOVERY_THREAD = "build kill recovery"
BUILD_STEPS = CARGO_BUILD_VERBS | {"cargo", "cargo-nextest", "fmt"}
# These programs own the stop of the commands below them.
OWN_STOP_PROGRAMS = frozenset({"validate_ci.sh", "ci_cargo_front.py", "gate.py"})
QUEUE_PLACE = "queue_place.py"
# The queue record of an ended kept place needs words. These stand in when the user types none.
KEPT_PLACE_WORDS = "Kill on the Builds page"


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
class MergeTestCandidate:
    """The merge run that owns each part of one merge test, and the group or urgent claim that it runs."""

    row_pid: int
    row_start: str
    held_id: str

    @property
    def step(self) -> str:
        return "merge test"

    @property
    def reference(self) -> str:
        return sha256(json.dumps(("merge-test", self.row_pid, self.row_start)).encode()).hexdigest()


@dataclass(frozen=True)
class CiRunCandidate:
    """The GitHub run that owns a CI row, and the runner job of that row."""

    row_pid: int
    row_start: str
    github_run: admission_records.GitHubRun
    runner: str
    machine: Literal["natedev", "mac"]
    started_at: float

    @property
    def step(self) -> str:
        return "CI run"

    @property
    def reference(self) -> str:
        run = self.github_run
        return sha256(json.dumps(("ci-run", run.repository, run.run_id, run.attempt)).encode()).hexdigest()


@dataclass(frozen=True)
class KeptPlaceCandidate:
    """The place that the queue keeps for the next run of a unit. No process holds it."""

    kept_id: str
    unit: str
    job: str

    @property
    def step(self) -> str:
        return f"{self.unit} kept place{f': {self.job}' if self.job else ''}"

    @property
    def reference(self) -> str:
        return sha256(json.dumps(("kept-place", self.kept_id)).encode()).hexdigest()


def kept_candidate(place: admission_records.HeldPlace, names: StepNames) -> KeptPlaceCandidate:
    return KeptPlaceCandidate(admission_records.kept_id(place), place.unit, names.shown(place.job))


type AnyKillCandidate = (KillCandidate | VerifiedVerifyCall | OutsideKillCandidate | GateRunCandidate
                         | MergeTestCandidate | CiRunCandidate | KeptPlaceCandidate)


def candidate_pid(run: AnyKillCandidate) -> int | None:
    """The PID that names the row, or None for a kept place."""
    return None if isinstance(run, KeptPlaceCandidate) else run.row_pid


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
    """The process and session that identify a run on the Builds page."""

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
    recipient: staff.StaffId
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
    recipient: staff.StaffId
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
    recipient: staff.StaffId
    starter: str
    recipient_name: str
    recipient_role: str
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


@dataclass(frozen=True)
class OutsideKillTarget:
    candidate: OutsideKillCandidate
    route: DetachedCommand | OutsideCommandTree
    recipient: staff.StaffId
    starter: str
    recipient_name: str
    recipient_role: str


@dataclass(frozen=True)
class RowProcess:
    machine: Literal["natedev", "mac"]


@dataclass(frozen=True)
class ProcessTarget:
    """A single process without a registered caller."""
    candidate: GateRunCandidate | OutsideKillCandidate
    route: RowProcess
    starter: str
    recipient: staff.StaffId = staff.StaffId("")
    recipient_name: str = ""
    recipient_role: str = ""


@dataclass(frozen=True)
class MergeTestRun:
    """The detached run that holds the whole merge run and its test parts."""

    record: Path
    run_slice: process_stop.RunSliceIdentity


@dataclass(frozen=True)
class MergeTestKillTarget:
    candidate: MergeTestCandidate
    route: MergeTestRun
    recipient: staff.StaffId
    starter: str
    recipient_name: str
    recipient_role: str


@dataclass(frozen=True)
class GitHubCancel:
    """GitHub cancels the whole run. It then ends each job of the run."""


@dataclass(frozen=True)
class CiKillTarget:
    """A CI run has no registered caller, so no session gets a message."""

    candidate: CiRunCandidate
    route: GitHubCancel
    starter: str
    recipient: staff.StaffId = staff.StaffId("")
    recipient_name: str = ""
    recipient_role: str = ""


@dataclass(frozen=True)
class KeptPlaceEnd:
    """The build queue service ends the kept place."""


@dataclass(frozen=True)
class KeptPlaceKillTarget:
    """A kept place with no recipient sends no message."""

    candidate: KeptPlaceCandidate
    route: KeptPlaceEnd
    recipient: staff.StaffId = staff.StaffId("")
    starter: str = ""
    recipient_name: str = ""
    recipient_role: str = ""


@dataclass(frozen=True)
class CiRunMissing:
    """A CI row that records no GitHub run, and no running job at GitHub is known to own it."""


def ci_row_candidate(pid: int, recorded: admission_records.CiGitHubRun, runner: str, machine: Literal["natedev", "mac"],
                     started_at: float, jobs: ci_runs.RunnerJobs) -> CiRunCandidate | CiRunMissing:
    if runner and isinstance(recorded, admission_records.GitHubRun):
        return CiRunCandidate(pid, "", recorded, runner, machine, started_at)
    job = jobs.owner(machine, runner, started_at)
    return CiRunMissing() if job is None else CiRunCandidate(pid, "", job.run, job.runner, machine, started_at)


def ci_candidate(step: admission_records.RunningStep,
                 jobs: ci_runs.RunnerJobs) -> CiRunCandidate | CiRunMissing | NoKillCandidate:
    if not step.ci_runner or not isinstance(step.pid, int) or step.started_at <= 0:
        return NoKillCandidate()
    return ci_row_candidate(step.pid, step.github_run, step.ci_runner, "natedev", step.started_at, jobs)


def mac_ci_candidate(build: queue_view.MacBuild,
                     jobs: ci_runs.RunnerJobs) -> CiRunCandidate | CiRunMissing | NoKillCandidate:
    if not (build.ci_runner or mac_ci(build)) or build.started_at <= 0:
        return NoKillCandidate()
    return ci_row_candidate(build.pid, build.github_run, build.ci_runner, "mac", build.started_at, jobs)


def ci_job_runs(run: CiRunCandidate) -> bool:
    """Whether exactly one running job of the GitHub run has the runner, the machine and the start of the row."""
    github = run.github_run
    jobs = [job for job in ci.running_jobs(github.repository, github.run_id, github.attempt)
            if job["runner_name"] == run.runner and job["started_at"] is not None
            and ci_runs.job_machine(job) == run.machine
            and datetime.fromisoformat(job["started_at"]).timestamp() <= run.started_at]
    return len(jobs) == 1


def mac_ci(build: queue_view.MacBuild) -> bool:
    return build.origin is queue_view.MacBuildOrigin.CI or build.gate_label is queue_view.MacGateLabel.CI


def mac_target(build: queue_view.MacBuild) -> ProcessTarget | None:
    if (mac_ci(build) or build.ci_runner or build.gate_label is not queue_view.MacGateLabel.PLACEMENT
            or not build.gate_placement or build.verify_call_id
            or re.search(r"-step-[0-9]+$", build.gate_placement.partition("/")[0])):
        return None
    if build.pid <= 1 or build.started_at <= 0 or not float(build.started_at).is_integer():
        return None
    step, _ = queue_view.mac_command_step(build)
    run = GateRunCandidate(build.pid, str(int(build.started_at)), "mac", step or "Mac build")
    return ProcessTarget(run, RowProcess("mac"), "Mac")


# The Mac activity reader stores the epoch second of ps lstart. process_start reads lstart in UTC.
MAC_PROCESS_CHECK = """
import calendar, os, signal, subprocess, sys, time
from scripts.lib import process_start
if sys.platform != "darwin":
    sys.exit(1)
pid, start, send = map(int, sys.argv[1:])
if pid <= 1 or start <= 0:
    sys.exit(1)
identity = process_start.process_start(pid)
if isinstance(identity, process_start.Unreadable):
    sys.exit(1)
if not isinstance(identity, process_start.Started) or calendar.timegm(
        time.strptime(identity.start, "%a %b %d %H:%M:%S %Y")) != start:
    print("ended")
else:
    try:
        owner = subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "user="], text=True).strip()
        if not owner or owner == "hana-ci":
            sys.exit(1)
        if send:
            os.kill(pid, signal.SIGTERM)
        print("running")
    except ProcessLookupError:
        print("ended")
"""


def mac_process(pid: int, start: str, send: bool) -> str:
    settings = conf.read("mac_test")
    command = 'cd "$HOME/.claude" && scripts/lib/py -c ' + shlex.join(
        [MAC_PROCESS_CHECK, str(pid), start, str(int(send))])
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o",
        f"ConnectTimeout={settings.number('connect_timeout_s'):g}", settings.text("host"), command],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=10)
    status = result.stdout.strip()
    if status == "ended":
        raise ProcessLookupError
    if status != "running":
        raise ValueError("The Mac did not confirm the process and its owner.")
    return status


@contextmanager
def checked_process(pid: int, start: str) -> Generator[int]:
    if not process_stop.supported() or pid <= 1:
        raise ValueError("The server cannot check this process.")
    descriptor = os.pidfd_open(pid)
    try:
        identity = process_start.proc_table_start(pid, PROC)
        if isinstance(identity, process_start.Unreadable):
            raise ValueError(f"The server cannot read the process start. {identity.reason}")
        if identity != process_start.Started(start):
            raise ProcessLookupError
        yield descriptor
    finally:
        os.close(descriptor)


type AnyKillTarget = (KillTarget | OutsideKillTarget | GateKillTarget | TreeKillTarget | ProcessTarget
                      | MergeTestKillTarget | CiKillTarget | KeptPlaceKillTarget)
# These runs own more than the row that the user clicks.
type SharedKillTarget = MergeTestKillTarget | CiKillTarget


def remote_claims_for(target: AnyKillTarget) -> tuple[placement.ProviderClaimReference, ...]:
    return (target.remote_claims if isinstance(target, (KillTarget, GateKillTarget, TreeKillTarget)) else ())


def shared_warning(target: SharedKillTarget) -> str:
    return "This stops the whole merge test." if isinstance(target, MergeTestKillTarget) else "This cancels the whole CI run."


def notice_recipient(members: staff.StaffSnapshot, caller: staff.StaffRow) -> tuple[staff.StaffId, str, str, str]:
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
    """Name the program of the process. A process that waits in wait.sh is the program that it becomes again."""
    process = processes.get(pid)
    if process is None:
        return ""
    args = live_process_arguments(PROC / str(pid), process.start)
    if not isinstance(args, list):
        return ""
    name = command_program(args)
    return command_program(waits.finish_command(args)) if name == waits.WAIT_SHELL.name else name


def process_allows_kill(pid: int) -> bool:
    started = process_start.proc_table_start(pid, PROC)
    if not isinstance(started, process_start.Started):
        return isinstance(started, (process_start.Gone, process_start.Zombie))
    arguments = live_process_arguments(PROC / str(pid), started.start)
    if isinstance(arguments, list) and arguments:
        return not detached_runs.command_requires_own_stop(arguments)
    # A process that ends during the read has no arguments; a second state read shows the end.
    return isinstance(process_start.proc_table_start(pid, PROC), (process_start.Gone, process_start.Zombie))


def gate_ancestor(pid: int, processes: dict[int, memory_admit.ProcessIdentity]) -> bool:
    while (process := processes.get(pid)) is not None:
        arguments = live_process_arguments(PROC / str(pid), process.start)
        if isinstance(arguments, list) and detached_runs.command_requires_own_stop(arguments):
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
    run: OutsideKillCandidate, recipient: staff.StaffId,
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
        group = detached_runs.command_group(path)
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
                if not isinstance(arguments, list) or not arguments or detached_runs.command_requires_own_stop(arguments):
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
            if not path.is_absolute() or path.parent.name != detached_runs.DETACHED_RUNS_DIR:
                return UnreadableDetachedRecord()
            return DetachedRecordPath(path)
    return NoDetachedRecord()


def detached_leader(path: Path, pid: int, recipient: staff.StaffId,
                    processes: dict[int, memory_admit.ProcessIdentity], *, verify: bool) -> DetachedCommand | NoStopRoute:
    raw = worker_lifecycle.read_json_object(path)
    if raw.get("completion_after_slice_cleanup") is not True:
        raise ValueError("The detached run has no slice completion contract")
    group = detached_runs.command_group(path)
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


def detached_command(run: KillCandidate, recipient: staff.StaffId,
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


def verify_leader_route(pid: int, recipient: staff.StaffId,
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


def verify_call_route(run: VerifiedVerifyCall, recipient: staff.StaffId,
                      processes: dict[int, memory_admit.ProcessIdentity]) -> DetachedCommand | NoStopRoute:
    process = processes.get(run.row_pid)
    if (not process_stop.supported() or process is None or process.start != run.row_start
            or gate_ancestor(run.row_pid, processes)):
        return NoStopRoute()
    return verify_leader_route(run.row_pid, recipient, processes)


def stop_route(run: KillCandidate, recipient: staff.StaffId,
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
    """Find the only command child of the recorded run or its gate step supervisor.

    The supervisor names the command in its own arguments and starts only that command. So its child is the
    command by process number and start time, whatever program the child runs now: a gate replaces itself
    with wait.sh during an AWS run.
    """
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
    if len(command) != 1:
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

    The nearest verify.sh above the step holder must be the one checked child of a live copies.py run. A verify.sh
    that starts itself again in the nix shell stays the parent of that run and passes TERM on, so it is the one.
    """
    if not live(run.holder_pid, run.holder_start):
        return NoStopRoute()
    pid = run.holder_pid
    while (process := processes.get(pid)) is not None:
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            return NoStopRoute()
        if program(pid, processes) == "verify.sh" and program(process.parent, processes) != "verify.sh":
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


def copies_command_target(run: KillCandidate, members: staff.StaffSnapshot,
                          processes: dict[int, memory_admit.ProcessIdentity]) -> GateKillTarget | NoStopRoute:
    """A step below another command of copies.py, such as a shell command, stops by TERM to copies.py.

    copies.py passes TERM to its whole command group, removes its copy and ends.
    """
    caller = session_caller(members, run.session)
    if caller is None or not process_stop.supported() or not live(run.holder_pid, run.holder_start):
        return NoStopRoute()
    pid = run.holder_pid
    while (process := processes.get(pid)) is not None:
        command = program(pid, processes)
        if command in OWN_STOP_PROGRAMS:
            return NoStopRoute()
        if command == "copies.py":
            arguments = live_process_arguments(PROC / str(pid), process.start)
            parsed = parse_command_program(arguments) if isinstance(arguments, list) else OtherCommand()
            if isinstance(parsed, OtherCommand) or parsed[1][:1] != ["run"] or gate_ancestor(process.parent, processes):
                return NoStopRoute()
            return GateKillTarget(GateRunCandidate(pid, process.start, run.session, run.step),
                                  GateChild(pid, process.start, "copies.py"), *notice_recipient(members, caller))
        parent = processes.get(process.parent)
        if parent is None or int(parent.start) > int(process.start):
            return NoStopRoute()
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
            and ((is_box_target(claim.target) and claim.provider == "ssh") or (claim.target, claim.provider) == ("mac", "mac"))
            and claim.episode and claim.attempt and claim.claim_id
            and isinstance(step.measured, admission_records.RemoteMemoryUnavailable)
            and isinstance(step.verify, admission_records.VerifyCall)
            and isinstance(step.owner_run, LiveBuildRun) and not step.ci_runner and step.session_id):
        return RemoteVerifyOwner(step.owner_run, step.session_id, claim)
    return NoRemoteVerifyOwner()


def queued_target(run: KillCandidate, members: staff.StaffSnapshot, processes: dict[int, memory_admit.ProcessIdentity],
                  ) -> KillTarget | GateKillTarget | TreeKillTarget | NoStopRoute:
    """Pick the stop route of one queued row (List 1010).

    The order is: the detached record, the Verify call of copies.py, another command of copies.py,
    the session Cargo tree, then the session Verify leader.
    """
    target: KillTarget | GateKillTarget | TreeKillTarget | NoStopRoute = resolved_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = copies_verify_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = copies_command_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = session_cargo_target(run, members, processes)
    if isinstance(target, NoStopRoute):
        target = session_verify_target(run, members, processes)
    return target


class LiveReads:
    """Read the admission view, the staff rows and the process table at most once for one Kill request.

    A failed read is not kept, so each target source tries it again and fails alone.
    """

    @cached_property
    def view(self) -> admission_records.QueueRead:
        return admission_client.view()

    @cached_property
    def members(self) -> staff.StaffSnapshot:
        return staff.snapshot()

    @cached_property
    def processes(self) -> dict[int, memory_admit.ProcessIdentity]:
        return memory_admit.process_table(PROC)

    @cached_property
    def mac_builds(self) -> tuple[queue_view.MacBuild, ...]:
        reading = queue_view.read_mac_builds()
        return () if queue_view.mac_reading_status(reading, time.time()) else tuple(reading.builds)


def live_merge_targets(reads: LiveReads) -> dict[str, MergeTestKillTarget]:
    """Offer one Kill for each merge run whose push has not started."""
    if store.host_name() != "natedev" or not process_stop.supported():
        return {}
    result: dict[str, MergeTestKillTarget] = {}
    for land in land_runs.running_land_records():
        record = detached_record(land["pid"])
        if not isinstance(record, DetachedRecordPath) or not merge_can_stop(land, record.path):
            continue
        raw = worker_lifecycle.read_json_object(record.path)
        run_slice, owner = raw.get("command_slice"), raw.get("staff_id")
        caller = next((row for row in reads.members.rows if row.id == owner), None)
        if caller is None or raw.get("status") != "running" or not process_stop.is_slice_identity(run_slice):
            continue
        run = MergeTestCandidate(land["pid"], land["start"], land.get("group_id") or land.get("claim_id", ""))
        _, starter, _, _ = notice_recipient(reads.members, caller)
        owner_id, _, owner_name, owner_role = notice_recipient(reads.members, merge_line_owner(reads.members, caller))
        result[run.reference] = MergeTestKillTarget(run, MergeTestRun(record.path, run_slice),
                                                    owner_id, starter, owner_name, owner_role)
    return result


def merge_line_owner(members: staff.StaffSnapshot, caller: staff.StaffRow) -> staff.StaffRow:
    """The showrunner of the merge line gets the message of the Kill, because it decides when the merge runs again."""
    with suppress(ValueError, OSError):
        if (unit := land_runs.merge_unit(members=members)) is not None:
            return members.parent_of(unit) or caller
    return caller


def merge_can_stop(land: land_runs.LandRecord, record: Path) -> bool:
    from scripts.production import land_queue

    return land_queue.land_can_stop(land, record)


def merge_stop_words(run: MergeTestCandidate) -> str:
    """The start of the saved stop reason. It is not the reason of a stop that refuses a gate."""
    return f"nate stopped the merge test (pid {run.row_pid}) from the Builds page"


def live_ci_targets(reads: LiveReads) -> dict[str, CiKillTarget]:
    """Offer one Kill for each GitHub run with a running row. The press checks the job at GitHub."""
    if store.host_name() != "natedev":
        return {}
    jobs = ci_runs.saved_answer()
    runs = [mac_ci_candidate(build, jobs) for build in reads.mac_builds]
    with suppress(OSError, ValueError, admission_wire.AdmissionUnavailable):
        runs.extend(ci_candidate(entry.step, jobs) for entry in reads.view.explanation.running)
    result: dict[str, CiKillTarget] = {}
    for run in runs:
        if isinstance(run, CiRunCandidate):
            _ = result.setdefault(run.reference, CiKillTarget(run, GitHubCancel(), f"GitHub CI on {run.runner}"))
    return result


def kept_place_caller(place: admission_records.HeldPlace, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    """The caller of the failed run, or the unit of a worker that started it. Without one, the one member with the name of the unit.

    A worker can finish while the place stays, so a worker never gets the message.
    """
    if place.session_id and (caller := session_caller(members, place.session_id)) is not None:
        unit = members.parent_of(caller) if base_kind(caller.kind) == "worker" else caller
        if unit is not None:
            return unit
    named = [row for row in members.rows if row.name == place.unit and base_kind(row.kind) != "worker"]
    return named[0] if len(named) == 1 else None


def live_kept_targets(reads: LiveReads) -> dict[str, KeptPlaceKillTarget]:
    """Offer one Kill for each kept place in the queue."""
    if store.host_name() != "natedev" or not (places := reads.view.held_places):
        return {}
    names = read_step_names()
    result: dict[str, KeptPlaceKillTarget] = {}
    for place in places:
        run = kept_candidate(place, names)
        caller = kept_place_caller(place, reads.members)
        result[run.reference] = (KeptPlaceKillTarget(run, KeptPlaceEnd()) if caller is None
                                 else KeptPlaceKillTarget(run, KeptPlaceEnd(), *notice_recipient(reads.members, caller)))
    return result


def live_gate_targets(reads: LiveReads) -> dict[str, GateKillTarget | ProcessTarget]:
    machine = store.host_name()
    if machine != "natedev":
        return {}
    targets: dict[str, GateKillTarget | ProcessTarget] = {}
    for build in reads.mac_builds:
        if target := mac_target(build):
            targets[target.candidate.reference] = target
    with suppress(OSError, ValueError, admission_wire.AdmissionUnavailable):
        targets.update(gate_targets((entry.step for entry in reads.view.explanation.running), machine,
                                    lambda: reads.members, lambda: reads.processes))
    return targets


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


def live_targets(reads: LiveReads) -> dict[str, KillTarget | GateKillTarget | TreeKillTarget]:
    machine = store.host_name()
    if machine != "natedev":
        return {}
    explanation = reads.view.explanation
    steps = (entry.step for entry in explanation.running if memory_admit.running_has_reservation(entry.step))
    candidates = [run for step, reservation in zip(steps, explanation.decided_from.reservations, strict=True)
                  if isinstance(run := candidate(step, reservation, machine), KillCandidate)]
    verify_owners = [owner for entry in explanation.running
                     if isinstance(owner := remote_verify_owner(entry.step, machine), RemoteVerifyOwner)]
    between = between_steps_runs(explanation)
    if not candidates and not between and not verify_owners:
        return {}
    members = reads.members
    counts = Counter(run.reference for run in candidates)
    processes = reads.processes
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


class StopState(StrEnum):
    STOPPING = "Stopping"
    STOPPED = "Stopped"
    UNCONFIRMED = "Stop unconfirmed"
    ALREADY_ENDED = "Run already ended"
    PLACE_GONE = "Kept place already gone"


class DeliveryState(StrEnum):
    PENDING = ""
    SENT = "Message sent"
    QUEUED = "Message queued"
    FAILED = "Message failed"
    # The Alerts page switched the Kill notice off.
    OFF = "Message switched off"


class KillOffer(TypedDict):
    handle: str
    kill_number: int
    # None for a kept place, which has no process.
    pid: int | None
    started_by: str
    recipient_name: str
    step: str
    message: str
    # The Kill stops more than the row that the user clicks.
    warning: NotRequired[str]


class KillResult(TypedDict):
    reference: str
    kill_number: NotRequired[int]
    step: str
    pid: int | None
    stop: Literal[StopState.STOPPING, StopState.STOPPED, StopState.UNCONFIRMED, StopState.ALREADY_ENDED, StopState.PLACE_GONE]
    delivery: Literal[DeliveryState.PENDING, DeliveryState.SENT, DeliveryState.QUEUED, DeliveryState.FAILED, DeliveryState.OFF]
    time: str
    recipient_name: str
    recipient_role: str
    reason: NotRequired[str]


@dataclass(frozen=True)
class StopRequested:
    """The action records the request before it sends TERM."""


@dataclass(frozen=True)
class OutsidePausePending:
    """The action can have processes that need SIGCONT."""

    boot_id: str
    members: tuple[process_stop.ProcessLifetime, ...]


@dataclass(frozen=True)
class GateStopSent:
    """TERM went to the gate.py child. The stop ends when the copies.py run ends."""


@dataclass(frozen=True)
class ProcessStopPending:
    """Recovery must check the process before it permits another request."""


@dataclass(frozen=True)
class ProcessStopAccepted:
    request: Literal["TERM", "cancel"]
    deadline: float


@dataclass(frozen=True)
class AwaitingRemoteEnd:
    """The local run ended. Recovery checks the remote claims again."""

    outcome: Literal[StopState.STOPPED, StopState.ALREADY_ENDED]


@dataclass(frozen=True)
class SendingNotice:
    """The run ended after acceptance. The notice is pending."""


@dataclass(frozen=True)
class FinishedStop:
    """The action is complete."""

    finished_at: float = 0


@dataclass(frozen=True)
class SavedKillAction:
    id: str
    run: KillCandidate | VerifiedVerifyCall | OutsideKillCandidate | GateRunCandidate | MergeTestCandidate | CiRunCandidate | KeptPlaceCandidate
    result: KillResult
    recipient: staff.StaffId
    message: str
    stage: StopRequested | OutsidePausePending | GateStopSent | ProcessStopPending | ProcessStopAccepted | AwaitingRemoteEnd | SendingNotice | FinishedStop
    route: DetachedCommand | OutsideCommandTree | OutsideProcessTree | GateChild | RowProcess | MergeTestRun | GitHubCancel | KeptPlaceEnd
    remote_claims: tuple[placement.ProviderClaimReference, ...] = ()


def remote_claim_ended(claim: placement.ProviderClaimReference) -> bool:
    """Confirm that the exact GPU trial or Mac claim has ended."""
    try:
        if is_box_target(claim.target) and claim.provider == "ssh":
            trial = execution_identity.assigned_claim_id(claim.episode, claim.attempt)
            if trial != claim.claim_id:
                return False
            if gpu_trial_records.assigned_gpu_cleanup_confirmed(trial, require_cleanup_record=True):
                return True
            if claim.target == "cargo-aws":
                from scripts.aws_target import cargo_placement

                gpu_trial_records.stop_active_controller(trial, cargo_placement.controller_unit(trial))
            status = admission_client.placement_status(claim.episode, claim.attempt).status
            return (isinstance(status, admission_wire.KnownPlacementStatus) and status.claim == claim
                    and placement.assigned_claim_reference(status.assignment) == claim
                    and isinstance(status.state, placement.ClosedAssignment)
                    and gpu_trial_records.settled_gpu_attempt_never_booked(trial, claim.target))
        if (claim.target, claim.provider) == ("mac", "mac"):
            paths = claim_state.state_paths()
            identity = claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt)
            # Read the claim and any fence under the same lock as release and retirement.
            with paths.lock.open("rb") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                claims = (*claim_state.read_claims(paths), *claim_state.read_lost_mac_fences(paths))
                return (not claim_state.pending_start_exists(paths, identity)
                        and all(claim_state.claim_identity(held.record) != identity for held in claims))
    except (OSError, ValueError, subprocess.SubprocessError, admission_wire.AdmissionUnavailable):
        return False
    return False


def notification(run: AnyKillCandidate, at: datetime) -> str:
    if isinstance(run, KeptPlaceCandidate):
        job = f' "{run.job}"' if run.job else ""
        return f"nate killed your kept place{job} from the Builds page at {at:%H:%M %Z}."
    text = f'{detached_runs.BUILDS_STOP_REASON_PREFIX}{run.step}" (pid {run.row_pid}) from the Builds page at {at:%H:%M %Z}.'
    if isinstance(run, MergeTestCandidate):
        text += f" The merge stays stopped. To run it again: land_queue.py resume-group {run.held_id}"
    return text


@dataclass(frozen=True)
class RunningDetachedRun:
    """The record still shows an active run."""

    stop_committed: bool
    prior_refusal: bool


@dataclass(frozen=True)
class EndedDetachedRun:
    """The record shows completion or was pruned."""

    stop_committed: bool


@dataclass(frozen=True)
class ChangedDetachedRun:
    """The record lacks the saved identity or the completion contract."""


@dataclass(frozen=True)
class RefusedDetachedRun:
    """The detached stop refused the slice before it could finish the stop."""


def detached_run_state(
    route: DetachedCommand, recipient: staff.StaffId, *, notice_id: str = "",
) -> RunningDetachedRun | EndedDetachedRun | ChangedDetachedRun | RefusedDetachedRun:
    try:
        raw = cast(object, json.loads(route.record.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return EndedDetachedRun(stop_committed=False)
    if not isinstance(raw, dict):
        return ChangedDetachedRun()
    record = cast(dict[str, object], raw)
    run_slice = record.get("command_slice")
    if (record.get("completion_after_slice_cleanup") is not True
            or record.get("run_id") != route.record.stem or record.get("staff_id") != recipient
            or not process_stop.is_slice_identity(run_slice) or run_slice != route.run_slice):
        return ChangedDetachedRun()
    owns_stop = bool(notice_id) and record.get("stop_notice_id") == notice_id
    committed = owns_stop and stop_committed(record)
    prior_refusal = record.get("scope_error") == detached_runs.BUILDS_SLICE_STOP_REFUSAL
    if owns_stop and (not committed or prior_refusal):
        return RefusedDetachedRun()
    if record.get("status") == "running":
        return RunningDetachedRun(stop_committed=committed, prior_refusal=prior_refusal)
    return EndedDetachedRun(stop_committed=committed)


def request_stop(action: SavedKillAction) -> bool:
    """Ask the detached run stop path to stop the saved command."""
    route, run = action.route, action.run
    if not isinstance(route, DetachedCommand):
        return False

    def can_stop() -> bool:
        state = detached_run_state(route, action.recipient, notice_id=action.id)
        if not isinstance(state, RunningDetachedRun):
            return False
        if state.stop_committed:
            return True
        if isinstance(run, (GateRunCandidate, MergeTestCandidate, CiRunCandidate, KeptPlaceCandidate)):
            return False
        if isinstance(run, OutsideKillCandidate):
            return outside_stop_route(run, action.recipient) == route
        if isinstance(run, VerifiedVerifyCall):
            return verify_call_route(run, action.recipient, memory_admit.process_table(PROC)) == route
        return stop_route(run, action.recipient, memory_admit.process_table(PROC)) == route

    return detached_runs.stop_command(route.record, action.message.partition("\n")[0], check=can_stop,
                                      stop_notice_id=action.id)


@dataclass(frozen=True)
class RetryNotice:
    """The sender did not give a final delivery result."""


# The Kill notice row on the Alerts page (scripts/alerts/registry.py).
KILL_NOTICE_ALERT = 64


def deliver(action: SavedKillAction) -> DeliveryState | RetryNotice:
    from scripts.review_links.change_page import review_send_options

    if not switch.allowed(KILL_NOTICE_ALERT):
        return DeliveryState.OFF
    options = review_send_options(f"builds-kill:{action.id}", f"staff:{action.recipient}")
    response = session_send.send_words(action.message, "--to", f"staff:{action.recipient}", "--from", "nate",
                                       *options, urgent=False, timeout=send_budget.seconds())
    output = response.stdout
    if response.returncode == 0 and (output.startswith("SENT:") or
            output.startswith("SKIPPED:") and "postmaster confirmed delivery" in output):
        return DeliveryState.SENT
    if (response.returncode == 1 and output.startswith("QUEUED:")
            or response.returncode == 0 and output.startswith(("KEPT:", "SKIPPED:"))):
        return DeliveryState.QUEUED
    if response.returncode and any(line.startswith(("REFUSED:", "FAILED:", "HELD:"))
                                   for line in (output, response.stderr)):
        return DeliveryState.FAILED
    if response.returncode == 2 and response.stderr.startswith("send.py: "):
        return DeliveryState.FAILED
    return RetryNotice()


@dataclass(frozen=True)
class CachedKillOffer:
    target: AnyKillTarget
    expires_at: float

    def usable(self, now: float) -> bool:
        """The queue service checks the id of a kept place, so its offer stays usable until the server stops."""
        return isinstance(self.target, KeptPlaceKillTarget) or self.expires_at > now


class KillActions:
    """Persist each stop, recover its notice, and publish recent results."""

    def __init__(self, root: Path,
                 outside_targets: Callable[[LiveReads], Mapping[str, OutsideKillTarget | ProcessTarget]] | None = None) -> None:
        self._outside_targets: Callable[[LiveReads], Mapping[str, OutsideKillTarget | ProcessTarget]] | None = outside_targets
        self._folder: Path = root / ".review-link-build-kill"
        self._key: bytes = self._signing_key()
        self._lock: threading.Lock = threading.Lock()
        self._actions: dict[str, SavedKillAction] = {}
        self._offers: dict[str, CachedKillOffer] = {}
        self._retry: set[str] = set()
        self._worker: threading.Thread | None = None

    def _signing_key(self) -> bytes:
        path = self._folder / "signing-key"
        try:
            return bytes.fromhex(path.read_text())
        except FileNotFoundError:
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_file.sync_folder(self._folder.parent)
            # Concurrent starts read the same key even if another process publishes it first.
            _ = atomic_file.create_text_atomic(path, secrets.token_hex(32))
            return bytes.fromhex(path.read_text())

    def handle(self, target: AnyKillTarget, kill_number: int = 0) -> str:
        # Each row of a CI run can offer its one Kill, so the process of the row is not part of the offer.
        # A kept place has no process.
        row = ((0, "") if isinstance(target, (CiKillTarget, KeptPlaceKillTarget))
               else (target.candidate.row_pid, target.candidate.row_start))
        data = repr((target.candidate.reference, *row,
                     target.route, target.recipient, kill_number,
                     remote_claims_for(target))).encode()
        return hmac.new(self._key, data, sha256).hexdigest()

    def _cache(self, action: SavedKillAction) -> None:
        with self._lock:
            self._actions[action.run.reference] = action

    def _read(self, reference: str) -> SavedKillAction:
        text = (self._folder / f"{reference}.json").read_text()
        action = admission_wire.parse_record(text, SavedKillAction)
        if action.result["reference"] != reference or action.run.reference != reference:
            raise ValueError("the Builds stop record has a different run")
        if re.fullmatch(r"[0-9a-f]{32}", action.id) is None:
            raise ValueError("the Builds stop record has an invalid notice ID")
        _ = action.result.setdefault("kill_number", 0)
        return action

    def receipt(self, reference: str, offered_number: int) -> KillResult | NoStopRoute:
        """The saved stop has the next number after the offer. resume handles an unfinished stop."""
        if not re.fullmatch(r"[0-9a-f]{64}", reference):
            return NoStopRoute()
        try:
            saved = self._read(reference)
        except FileNotFoundError:
            return NoStopRoute()
        if saved.result.get("kill_number", 0) != offered_number + 1:
            return NoStopRoute()
        return saved.result

    def _save(self, action: SavedKillAction) -> None:
        reference = action.result["reference"]
        atomic_file.write_text_atomic(self._folder / f"{reference}.json", admission_wire.encode_record(action),
                                      new_file_mode=0o600)
        self._cache(action)

    def _notice_path(self, reference: str, notice_id: str) -> Path:
        return self._folder / f"{reference}.{notice_id}.notice"

    def _track_notice(self, action: SavedKillAction) -> None:
        assert isinstance(action.route, DetachedCommand)
        # Save the run path before the stop commit. The action file can disappear later.
        path = self._notice_path(action.run.reference, action.id)
        if not path.exists():
            atomic_file.write_text_atomic(path, str(action.route.record), new_file_mode=0o600)

    def _acknowledge_notice(self, record: Path, reference: str, notice_id: str) -> None:
        path = self._notice_path(reference, notice_id)
        if not path.exists():
            return
        try:
            # The atomic write syncs the file before replacement. Confirm the directory sync.
            atomic_file.sync_folder(self._folder)
            detached_runs.acknowledge_stop_notice(record, notice_id)
            path.unlink(missing_ok=True)
        except (OSError, ValueError, SystemExit) as error:
            print(f"review-links build kill {notice_id}: cannot acknowledge the stop notice: {error}", file=sys.stderr)

    def _release_notices(self, reference: str, active_id: str = "") -> None:
        for path in self._notice_files(reference):
            notice_id = path.stem.partition(".")[2]
            if notice_id != active_id:
                try:
                    record = Path(path.read_text())
                    if not record.is_absolute() or record.parent.name != detached_runs.DETACHED_RUNS_DIR:
                        raise ValueError("the Builds notice has an invalid run path")
                    self._acknowledge_notice(record, reference, notice_id)
                except (OSError, ValueError) as error:
                    print(f"review-links build kill {path}: {error}", file=sys.stderr)

    def _notice_files(self, reference: str) -> Iterator[Path]:
        return (path for path in self._folder.glob(f"{reference}.*.notice")
                if re.fullmatch(r"[0-9a-f]{32}", path.stem.partition(".")[2]) is not None)

    @contextmanager
    def _record_lock(self, reference: str) -> Generator[None]:
        self._folder.mkdir(exist_ok=True, mode=0o700)
        descriptor = os.open(self._folder / f"{reference}.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _can_offer_retry(self, action: SavedKillAction,
                         target: AnyKillTarget) -> bool:
        if not isinstance(action.stage, FinishedStop) or action.result["stop"] != StopState.UNCONFIRMED:
            return False
        if isinstance(action.route, DetachedCommand) and self._notice_path(action.run.reference, action.id).exists():
            return False
        return (not isinstance(target, KillTarget)
                or action.result.get("reason") == detached_runs.BUILDS_SLICE_STOP_REFUSAL)

    def _current_targets(self) -> dict[str, AnyKillTarget]:
        targets: dict[str, AnyKillTarget] = {}
        # The sources share one read of each input; one failed source leaves the other rows their Kill.
        reads = LiveReads()
        sources: tuple[Callable[[LiveReads], Mapping[str, AnyKillTarget]], ...] = (
            live_targets, live_gate_targets, live_merge_targets, live_ci_targets, live_kept_targets,
            *(() if self._outside_targets is None else (self._outside_targets,)))
        for source in sources:
            try:
                targets.update(source(reads))
            except (OSError, ValueError, admission_wire.AdmissionUnavailable):
                continue
        return targets

    def options(self, refresh_seconds: float,
                listed: frozenset[str] | None = None) -> tuple[dict[str, KillOffer], list[KillResult]]:
        now = time.time()
        cutoff = now - 2 * refresh_seconds
        with self._lock:
            for reference, action in tuple(self._actions.items()):
                if isinstance(action.stage, FinishedStop) and action.stage.finished_at <= cutoff:
                    del self._actions[reference]
            actions = dict(self._actions)
            self._offers = {reference: offer for reference, offer in self._offers.items() if offer.usable(now)}
        for reference in listed or ():
            try:
                actions[reference] = self._read(reference)
            except FileNotFoundError:
                _ = actions.pop(reference, None)
        targets = self._current_targets()
        now_in_zone = datetime.now(user_zone())
        offers: dict[str, KillOffer] = {}
        for reference, target in targets.items():
            if listed is not None and reference not in listed:
                continue
            action = actions.get(reference)
            if action is not None and not self._can_offer_retry(action, target):
                continue
            number = action.result.get("kill_number", 0) if action is not None else 0
            offers[reference] = {"handle": self.handle(target, number), "kill_number": number,
                                 "pid": candidate_pid(target.candidate), "started_by": target.starter,
                                 "recipient_name": target.recipient_name, "step": target.candidate.step,
                                 "message": notification(target.candidate, now_in_zone)}
            if isinstance(target, (MergeTestKillTarget, CiKillTarget)):
                offers[reference]["warning"] = shared_warning(target)
        if offers:
            deadline = now + 2 * refresh_seconds
            with self._lock:
                self._offers.update({reference: CachedKillOffer(targets[reference], deadline) for reference in offers})
        return offers, [action.result for action in actions.values()]

    def _finish(self, action: SavedKillAction, result: KillResult) -> SavedKillAction:
        finished = replace(action, result=result, stage=FinishedStop(time.time()))
        self._save(finished)
        if isinstance(action.stage, (StopRequested, AwaitingRemoteEnd)) and isinstance(action.route, DetachedCommand):
            self._acknowledge_notice(action.route.record, action.run.reference, action.id)
        return finished

    def _advance(self, action: SavedKillAction, *, recover_orphan: bool = False) -> SavedKillAction:
        if isinstance(action.route, RowProcess) and isinstance(action.stage, (StopRequested, ProcessStopPending, GateStopSent, ProcessStopAccepted)):
            return self._advance_process(action, action.route)
        if isinstance(action.run, CiRunCandidate) and isinstance(action.stage, (StopRequested, ProcessStopPending, ProcessStopAccepted)):
            return self._advance_ci(action, action.run)
        if isinstance(action.stage, OutsidePausePending):
            return self._recover_outside_pause(action, action.stage)
        if isinstance(action.stage, AwaitingRemoteEnd):
            action = self._local_ended(action, action.stage.outcome)
        elif isinstance(action.stage, (StopRequested, GateStopSent)) and isinstance(action.route, GateChild):
            action = self._advance_gate_run(action, action.route)
        elif isinstance(action.stage, StopRequested):
            route = action.route
            if isinstance(route, OutsideProcessTree):
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                             "reason": "The saved stop uses an older process list."})
            elif isinstance(route, OutsideCommandTree):
                action = self._advance_outside_tree(action, recover_orphan=recover_orphan)
            elif isinstance(route, DetachedCommand):
                action = self._advance_detached(action, route, recover_orphan=recover_orphan)
            elif isinstance(route, MergeTestRun):
                action = self._advance_merge_test(action, route)
            elif isinstance(route, KeptPlaceEnd):
                action = self._advance_kept_place(action)
        if isinstance(action.stage, SendingNotice):
            if isinstance(action.route, DetachedCommand):
                self._acknowledge_notice(action.route.record, action.run.reference, action.id)
            try:
                delivery = deliver(action)
            except (OSError, ValueError, subprocess.SubprocessError):
                return action
            if isinstance(delivery, RetryNotice):
                return action
            return self._finish(action, {**action.result, "delivery": delivery})
        return action

    def _local_ended(self, action: SavedKillAction,
                     outcome: Literal[StopState.STOPPED, StopState.ALREADY_ENDED] = StopState.STOPPED
                     ) -> SavedKillAction:
        if not all(remote_claim_ended(claim) for claim in action.remote_claims):
            if not isinstance(action.stage, AwaitingRemoteEnd):
                action = replace(action, stage=AwaitingRemoteEnd(outcome),
                                 result={**action.result, "stop": StopState.UNCONFIRMED})
                self._save(action)
            return action
        if outcome == StopState.ALREADY_ENDED:
            return self._finish(action, {**action.result, "stop": outcome})
        action = replace(action, stage=SendingNotice(), result={**action.result, "stop": StopState.STOPPED})
        self._save(action)
        return action

    def _advance_process(self, action: SavedKillAction, route: RowProcess) -> SavedKillAction:
        run = action.run
        if not isinstance(run, (GateRunCandidate, OutsideKillCandidate)):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The saved stop names a different run."})
        pid, start = run.row_pid, run.row_start
        send = isinstance(action.stage, StopRequested)
        if send:
            action = replace(action, stage=ProcessStopPending())
            self._save(action)
        try:
            if route.machine == "mac":
                _ = mac_process(pid, start, send)
            else:
                with checked_process(pid, start) as descriptor:
                    if send:
                        if (PROC / str(pid)).owner().startswith("hana-linux-"):
                            raise ValueError("Kill is not available for this run yet")
                        signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            if isinstance(action.stage, ProcessStopAccepted) and time.time() >= action.stage.deadline:
                raise ValueError(f"The process still runs after {action.stage.request}.")
            if isinstance(action.stage, (ProcessStopPending, GateStopSent)) and not send:
                raise ValueError("The stop was interrupted. The process still runs.")
        except ProcessLookupError:
            outcome = StopState.ALREADY_ENDED if send else StopState.STOPPED
            return self._finish(action, {**action.result, "stop": outcome, "delivery": DeliveryState.OFF})
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as error:
            reason = ("The Mac process check failed." if isinstance(error, subprocess.SubprocessError)
                      and "ssh" in str(error) else str(error))
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": reason, "delivery": DeliveryState.OFF})
        if send:
            grace = conf.read_or_repository("build_admission").number("program_stop_seconds")
            action = replace(action, stage=ProcessStopAccepted("TERM", time.time() + grace))
            self._save(action)
        return action

    def _advance_ci(self, action: SavedKillAction, run: CiRunCandidate) -> SavedKillAction:
        """Cancel the GitHub run once. Only the answer of GitHub proves its end."""
        github, stage = run.github_run, action.stage
        try:
            if not ci.warm():
                raise ValueError("The GitHub sign-in is not ready.")
            state = ci.attempt_run(github.repository, github.run_id, github.attempt)
            if state["status"] == "completed":
                stopped = not isinstance(stage, StopRequested) and state["conclusion"] == "cancelled"
                return self._finish(action, {**action.result, "delivery": DeliveryState.OFF,
                                             "stop": StopState.STOPPED if stopped else StopState.ALREADY_ENDED})
            if isinstance(stage, ProcessStopAccepted):
                if time.time() < stage.deadline:
                    return action
                raise ValueError("GitHub has not confirmed the end of the CI run.")
            if isinstance(stage, ProcessStopPending):
                raise ValueError("The cancel request was interrupted. The CI run still runs.")
            if not ci_job_runs(run):
                raise ValueError("GitHub shows no single running job for this row.")
            action = replace(action, stage=ProcessStopPending())
            self._save(action)
            ci.cancel_run(github.repository, github.run_id)
        except (ci.GhError, ValueError, KeyError, TypeError) as error:
            if isinstance(stage, ProcessStopAccepted) and time.time() < stage.deadline:
                return action
            print(f"review-links build kill {run.reference}: {error}", file=sys.stderr)
            unread = isinstance(error, (ci.GhError, json.JSONDecodeError, KeyError, TypeError))
            reason = "GitHub did not answer." if unread else str(error)
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": reason,
                                         "delivery": DeliveryState.OFF})
        # The same time in which the end of a cancelled AWS run must be proved.
        limit = conf.read_or_repository("cloud_gate").number("termination_timeout_s")
        action = replace(action, stage=ProcessStopAccepted("cancel", time.time() + limit))
        self._save(action)
        return action

    def _advance_kept_place(self, action: SavedKillAction) -> SavedKillAction:
        """End the place in the queue service. Each repeat has the same request ID, so the service ends it once."""
        run = action.run
        if not isinstance(run, KeptPlaceCandidate):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The saved stop names a different run."})
        words = action.message.partition("\n")[2].strip() or KEPT_PLACE_WORDS
        try:
            limit = conf.read_or_repository("build_queue").number("move_timeout_seconds")
            try:
                reply = admission_client.end_kept_place(action.id, run.kept_id, "nate", words, limit)
            except (OSError, ValueError):
                # The service can end the place and lose its answer. The same request ID gets the first answer.
                reply = admission_client.end_kept_place(action.id, run.kept_id, "nate", words, limit)
        except (OSError, ValueError) as error:
            print(f"review-links build kill {run.reference}: {error}", file=sys.stderr)
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The build queue service did not answer."})
        if isinstance(reply, admission_wire.Refused):
            if reply.reason == admission_wire.KEPT_PLACE_GONE_REASON:
                return self._finish(action, {**action.result, "stop": StopState.PLACE_GONE})
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": reply.reason})
        if not action.recipient:
            return self._finish(action, {**action.result, "stop": StopState.STOPPED, "delivery": DeliveryState.OFF})
        return self._local_ended(action)

    def _advance_merge_test(self, action: SavedKillAction, route: MergeTestRun) -> SavedKillAction:
        """Stop the slice of the whole merge run with the stop that a Merge first order uses.

        The merge stays stopped until resume-group. The hold comes before the stop, so no line pass
        can start the merge again between them.
        """
        from scripts.production import land_queue

        run = action.run
        if not isinstance(run, MergeTestCandidate):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The saved stop names a different run."})

        def land() -> land_runs.LandRecord | None:
            return next((land for land in land_runs.running_land_records()
                         if (land["pid"], land["start"]) == (run.row_pid, run.row_start)), None)

        def can_stop() -> bool:
            # A committed stop can end the land process first. The same stop then ends the rest of the slice.
            return (stop_committed(worker_lifecycle.read_json_object(route.record))
                    or (current := land()) is not None and merge_can_stop(current, route.record))

        words = merge_stop_words(run)
        failure = ""
        if not process_stop.slice_has_ended(route.run_slice):
            if not stop_committed(worker_lifecycle.read_json_object(route.record)):
                land_queue.hold_killed(run.held_id)
            try:
                _ = detached_runs.stop_command(route.record, f"{words} at {action.result['time']}.", check=can_stop)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failure = str(error)
        record = worker_lifecycle.read_json_object(route.record)
        if not stop_committed(record):
            land_queue.release_killed(run.held_id)
        ours = (stop_committed(record) and str(record.get("stop_reason", "")).startswith(words)
                or land_queue.killed(run.held_id))
        if not process_stop.slice_has_ended(route.run_slice):
            if failure or stop_committed(record):
                reason = "A process of the merge test still runs."
            elif land() is None:
                reason = "The merge run changed before the stop."
            else:
                reason = "The merge is already on its way to main."
        elif (cleanup := process_stop.unconfirmed_gate_controllers(route.run_slice)).units or cleanup.unreadable_records:
            reason = "The end of a test part is not confirmed."
        else:
            return self._local_ended(action, StopState.STOPPED if ours else StopState.ALREADY_ENDED)
        print(f"review-links build kill {run.reference}: {failure or reason}", file=sys.stderr)
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": reason})

    def _advance_gate_run(self, action: SavedKillAction, route: GateChild) -> SavedKillAction:
        """Send TERM once to the checked process; the stop is done only when the run (copies.py or verify.sh) ends."""
        run = action.run
        if not isinstance(run, GateRunCandidate):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                         "reason": "The saved stop names a different run."})
        if not live(run.row_pid, run.row_start):
            outcome = StopState.STOPPED if isinstance(action.stage, GateStopSent) else StopState.ALREADY_ENDED
            return self._local_ended(action, outcome)
        if isinstance(action.stage, StopRequested):
            try:
                with process_stop.pin_process(process_stop.ProcessLifetime(route.pid, route.start)) as descriptor:
                    signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            except ProcessLookupError:
                # The child already ended. copies.py removes its copy and ends after it.
                pass
            except OSError as error:
                print(f"review-links build kill {run.reference}: {error}", file=sys.stderr)
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                             "reason": "The server could not signal the run."})
            action = replace(action, stage=GateStopSent())
            self._save(action)
        return action

    def _advance_outside_tree(self, action: SavedKillAction, *, recover_orphan: bool) -> SavedKillAction:
        run = action.run
        if isinstance(run, KillCandidate):
            # A session Cargo step stops from its queue place process (List 1010 row e).
            run = OutsideKillCandidate(run.holder_pid, run.holder_start, run.step)
        if recover_orphan or not isinstance(run, OutsideKillCandidate):
            return self._finish_interrupted_outside_stop(action)
        try:
            outcome = stop_outside_tree(run, save_pause=lambda members: self._save_outside_pause(action, members))
        except OutsidePauseRecoveryNeeded:
            raise
        except (OSError, ValueError) as error:
            print(f"review-links build kill {action.run.reference}: {error}", file=sys.stderr)
            reason = "The server could not check or signal the process tree."
        else:
            if isinstance(outcome, OutsideTreeEmpty):
                return self._local_ended(action)
            reason = (outcome.reason if isinstance(outcome, OutsideIdentityUnconfirmed)
                      else f"Still running after Kill: pid {outcome.pid}")
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": reason})

    def _save_outside_pause(self, action: SavedKillAction, members: tuple[process_stop.ProcessLifetime, ...]) -> None:
        stage = OutsidePausePending(boot_identity.boot_identity(), members) if members else StopRequested()
        try:
            self._save(replace(action, stage=stage))
        except OSError as error:
            raise OutsidePauseRecoveryNeeded(str(error)) from error

    def _finish_interrupted_outside_stop(self, action: SavedKillAction) -> SavedKillAction:
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                     "reason": "The stop was interrupted before the tree could be confirmed empty."})

    def _recover_outside_pause(self, action: SavedKillAction, pause: OutsidePausePending) -> SavedKillAction:
        if pause.boot_id != boot_identity.boot_identity():
            return self._finish_interrupted_outside_stop(action)
        pending: list[process_stop.ProcessLifetime] = []
        failure = None
        for process in pause.members:
            try:
                observed = process_start.proc_table_start(process.pid, PROC)
                if isinstance(observed, process_start.Unreadable):
                    raise OSError(f"Cannot read PID {process.pid}: {observed.reason}")
                if observed == process_start.Started(process.start):
                    with process_stop.pin_process(process) as descriptor:
                        resume_outside_process(descriptor)
            except ProcessLookupError:
                continue
            except OSError as error:
                pending.append(process)
                failure = error
        if failure is not None:
            if len(pending) < len(pause.members):
                self._save(replace(action, stage=replace(pause, members=tuple(pending))))
            raise failure
        return self._finish_interrupted_outside_stop(action)

    def _advance_detached(self, action: SavedKillAction, route: DetachedCommand, *,
                          recover_orphan: bool) -> SavedKillAction:
        if action.result["stop"] != StopState.STOPPING:
            action = replace(action, result={**action.result, "stop": StopState.STOPPING})
            self._save(action)
        self._track_notice(action)
        state = detached_run_state(route, action.recipient, notice_id=action.id)
        if isinstance(state, RunningDetachedRun):
            retry = False
            try:
                _ = request_stop(action)
            except detached_runs.BuildsSliceStopRefused:
                return self._refuse_detached(action)
            except detached_runs.BuildsSliceProcessSurvived as error:
                return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED, "reason": str(error)})
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"review-links build kill {action.run.reference}: {error}", file=sys.stderr)
                retry = True
            state = detached_run_state(route, action.recipient, notice_id=action.id)
            if recover_orphan and isinstance(state, RunningDetachedRun) and state.stop_committed:
                detached_runs.reap_orphan(route.record)
                state = detached_run_state(route, action.recipient, notice_id=action.id)
            if isinstance(state, RunningDetachedRun):
                if not state.stop_committed and not retry:
                    if state.prior_refusal:
                        return self._refuse_detached(action)
                    return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
                return action
        if isinstance(state, ChangedDetachedRun):
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
        if isinstance(state, RefusedDetachedRun):
            return self._refuse_detached(action)
        if not state.stop_committed:
            return self._local_ended(action, StopState.ALREADY_ENDED)
        if not process_stop.slice_has_ended(route.run_slice):
            return action
        cleanup = process_stop.unconfirmed_gate_controllers(route.run_slice)
        details = (*cleanup.units, *(f"unreadable controller record {record.path.name}: {record.reason}"
                                     for record in cleanup.unreadable_records))
        if details:
            print(f"review-links build kill {action.run.reference}: cleanup unconfirmed for {', '.join(details)}",
                  file=sys.stderr)
            return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED})
        return self._local_ended(action)

    def _refuse_detached(self, action: SavedKillAction) -> SavedKillAction:
        return self._finish(action, {**action.result, "stop": StopState.UNCONFIRMED,
                                     "reason": detached_runs.BUILDS_SLICE_STOP_REFUSAL})

    def _recover(self, references: tuple[str, ...]) -> None:
        for reference in references:
            try:
                with self._record_lock(reference):
                    try:
                        action = self._read(reference)
                    except FileNotFoundError:
                        self._release_notices(reference)
                    else:
                        if isinstance(action.stage, FinishedStop):
                            self._release_notices(reference)
                        else:
                            self._release_notices(reference, action.id)
                            action = self._advance(action, recover_orphan=True)
                            if not isinstance(action.stage, FinishedStop):
                                continue
                    if not any(self._notice_files(reference)):
                        with self._lock:
                            self._retry.discard(reference)
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)

    def retry_pending(self) -> None:
        """Start one recovery pass from the server maintenance cycle."""
        with self._lock:
            if self._retry and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(target=self._recover, args=(tuple(self._retry),),
                                                name=RECOVERY_THREAD, daemon=True)
                self._worker.start()

    def resume(self) -> None:
        references = {path.stem for path in self._folder.glob("*.json")}
        references.update(path.name.partition(".")[0] for path in self._folder.glob("*.notice"))
        for reference in sorted(references):
            if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
                continue
            try:
                with self._record_lock(reference):
                    active_id = ""
                    try:
                        action = self._read(reference)
                    except FileNotFoundError:
                        pass
                    else:
                        self._cache(action)
                        if not isinstance(action.stage, FinishedStop):
                            active_id = action.id
                    self._release_notices(reference, active_id)
                    if active_id or any(self._notice_files(reference)):
                        with self._lock:
                            self._retry.add(reference)
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)
                continue
        self.retry_pending()

    def stop(self, reference: str, handle: str, words: str, kill_number: int = 0, *,
             stored: bool = False) -> KillResult | NoStopRoute:
        if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
            return NoStopRoute()
        with self._lock:
            offered = self._offers.get(reference)
        if (offered is not None and offered.usable(time.time())
                and hmac.compare_digest(self.handle(offered.target, kill_number), handle)):
            target = offered.target
        elif stored:
            current_target = self._current_targets().get(reference)
            if current_target is None or not hmac.compare_digest(self.handle(current_target, kill_number), handle):
                return NoStopRoute()
            target = current_target
        else:
            return NoStopRoute()
        run = target.candidate
        with self._record_lock(reference):
            try:
                previous = self._read(reference)
            except FileNotFoundError:
                current_number = 0
            else:
                if not self._can_offer_retry(previous, target):
                    return NoStopRoute()
                current_number = previous.result.get("kill_number", 0)
            if current_number != kill_number:
                return NoStopRoute()
            if isinstance(target, OutsideKillTarget):
                current = self._outside_targets(LiveReads()).get(reference) if self._outside_targets is not None else None
                if current is None or self.handle(current, kill_number) != handle:
                    return NoStopRoute()
            if isinstance(target, TreeKillTarget):
                current_tree = live_targets(LiveReads()).get(reference)
                if current_tree is None or self.handle(current_tree, kill_number) != handle:
                    return NoStopRoute()
            if isinstance(target, GateKillTarget):
                # Use the same source that offered the route.
                current_gate = (live_gate_targets if target.route.program == "gate.py" else live_targets)(LiveReads()).get(reference)
                if current_gate is None or self.handle(current_gate, kill_number) != handle:
                    return NoStopRoute()
            if isinstance(target, MergeTestKillTarget):
                current_merge = live_merge_targets(LiveReads()).get(reference)
                if current_merge is None or self.handle(current_merge, kill_number) != handle:
                    return NoStopRoute()
            route = target.route
            state = detached_run_state(route, target.recipient) if isinstance(route, DetachedCommand) else None
            if isinstance(state, (ChangedDetachedRun, RefusedDetachedRun)):
                return NoStopRoute()
            if isinstance(target, KillTarget) and isinstance(route, DetachedCommand) and isinstance(state, RunningDetachedRun):
                queued = (resolved_target(target.candidate, staff.snapshot(), memory_admit.process_table(PROC))
                          if isinstance(run, VerifiedVerifyCall) and not target.remote_claims
                          else live_targets(LiveReads()).get(reference))
                if not isinstance(queued, KillTarget) or self.handle(queued, kill_number) != handle:
                    state = detached_run_state(route, target.recipient)
                    if not isinstance(state, EndedDetachedRun):
                        return NoStopRoute()
            at = datetime.now(user_zone())
            message = notification(run, at)
            result: KillResult = {"reference": reference, "kill_number": current_number + 1, "step": run.step,
                                  "pid": candidate_pid(run),
                                  "stop": StopState.STOPPING, "delivery": DeliveryState.PENDING,
                                  "time": at.strftime("%H:%M %Z"), "recipient_name": target.recipient_name,
                                  "recipient_role": target.recipient_role}
            body = f"{message}\n{words}" if words else message
            action = SavedKillAction(secrets.token_hex(16), run, result, target.recipient, body, StopRequested(),
                                     route, remote_claims_for(target))
            self._save(action)
            try:
                action = (self._local_ended(action, StopState.ALREADY_ENDED) if isinstance(state, EndedDetachedRun)
                          else self._advance(action))
            except (OSError, ValueError) as error:
                print(f"review-links build kill {reference}: {error}", file=sys.stderr)
                action = self._read(reference)
            if not isinstance(action.stage, FinishedStop) or any(self._notice_files(reference)):
                with self._lock:
                    self._retry.add(reference)
            return action.result
