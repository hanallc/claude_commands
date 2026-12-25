"""Prove the staff row of a queue caller and the producer permissions it holds (List 845, List 2602).

No caller word names a machine (L2602 part a). A producer's permission pins the next run of a staff row.
The kernel names the peer process of each request. The service walks the parent
chain from that process to the Claude session that started it, and the staff
record gives the session's kind. A caller cannot change its parent chain, so a
flag or an environment value of the caller proves nothing here.

A detached run has no session on its chain: its supervisor left the starting
session. Its run record names the staff row that started it. The record counts
only when its supervisor process is on the caller's chain.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re

from scripts.agents import detached_run_record, worker_lifecycle
from scripts.build_queue import admission_records, admission_wire as wire
from scripts.build_queue import placement
from scripts.build_targets import target_config
from scripts.lib import unit_runs
from scripts.lib.session_paths import sessions_directory
from scripts.message import session_records
from scripts.production import staff
from scripts.production.nightly_schedule import NIGHTLY_UNIT

# A natedev permission given as a reservation never ends its purpose; a Mac hold keeps tests off the Mac (user, 2026-10-18).
RESERVATION_WORDS = re.compile(
    r"(^|[^a-z])(reserve|reserved|reservation|hold|holds|held|blocked|claim|claims|busy|showrunner|ruling)([^a-z]|$)")
# Codex names its processes codex and codex-code-mode; a worker runs below them.
CODEX_PROCESS_PREFIX = "codex"
PROC_ROOT = Path("/proc")
# The program of the editor Zed. Its task terminals start the commands of the user (List 6096).
ZED_PROGRAM = Path.home() / ".local/zed.app/libexec/zed-editor"
# The kernel adds this text when an update replaced the program file of a live process.
REPLACED_PROGRAM = " (deleted)"
# detached_runs sets this in the command environment of each detached run.
DETACHED_RECORD_ENVIRONMENT = "UNIT_DETACHED_RECORD"
# The nightly timer's service. A session process is never in its cgroup.
NIGHTLY_SERVICE = f"{NIGHTLY_UNIT}.service"
# The full cgroup of the nightly run: a unit of this user's manager, the user the queue runs as (producer 17:00).
NIGHTLY_CGROUP = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/{NIGHTLY_SERVICE}"
# The full cgroup of the folder sweep: a system unit; its Mac command needs macOS by its job (List 2602).
FOLDER_SWEEP_CGROUP = "/system.slice/build-folder-sweep.service"


@dataclass(frozen=True)
class ProducerCaller:
    """A producer session started the request."""

    name: str


@dataclass(frozen=True)
class NotProducer:
    """No producer session is proved for the request.

    member_id names the caller's staff row when the chain proves one; a producer permission can be held by it (List 2602).
    mac_job is true when the caller is in the full cgroup of a service with a Mac job: the nightly run or the folder sweep.
    The full path is compared, so a unit of the same name in another tree is not a Mac job (producer 17:00).
    Root sets the system cgroup of the folder sweep. The user can start a unit in its own tree, so the nightly proof
    holds against our tools' flags, arguments and fields, not against a process that forges its unit on purpose.
    The Mac smoke has no such service, so it needs a producer's permission (producer, 16:20).
    session_id is the current session of that staff row, read from the staff record and not from the request.
    member_id is the permission holder of the row (a worker's unit); staff_id is the row itself (L3152).
    """

    reason: str
    member_id: str = ""
    mac_job: bool = False
    session_id: str = ""
    staff_id: str = ""


def permission_holder(row: staff.StaffRow) -> str:
    """The staff id that holds a machine permission for this row: a unit or showrunner itself, a worker its unit (List 2602)."""
    if row.kind in ("unit", "showrunner") or not isinstance(row.parent, staff.ReportsTo):
        return str(row.id)
    return str(row.parent.id)


type CallerRole = ProducerCaller | NotProducer
type MemberReader = Callable[[str], staff.StaffRow | None]


@dataclass(frozen=True)
class _ProcessStat:
    name: str
    parent: int
    start: str
    tty: int


@dataclass(frozen=True)
class UserTerminal:
    """A terminal with a complete process chain and no agent."""


type HoldCaller = staff.StaffRow | UserTerminal | NotProducer


def user_terminal(lineage: Iterable[tuple[str, Mapping[str, str], bool]]) -> bool:
    markers = {"CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "UNIT_RUN_DIR", "UNIT_SESSION_DIR",
               "PLAN_DELEGATE_BOARD_DIR", "PLAN_DELEGATE_SESSION_DIR", DETACHED_RECORD_ENVIRONMENT}
    terminal = False
    for command, environment, attached in lineage:
        if command == "claude" or command.startswith(CODEX_PROCESS_PREFIX) or any(environment.get(key) for key in markers):
            return False
        terminal |= attached
    return terminal


# Each placement request sends its command kind (List 2760).
NO_COMMAND_KIND = f"{wire.NAMED_MACHINES_RULE} The request sends no command kind, and the queue reads no kind from a step name."

# A Mac copy that the queue cannot bind to a test step of the caller's own run (producer 00:54, point 5).
COPY_REFUSAL = (f"{wire.NAMED_MACHINES_RULE} The queue cannot prove this copy: it is not the nextest command of a live "
                + "test step of the caller's own run.")


def request_fact(request: wire.PlacementRequest) -> target_config.StepFact | None:
    """The step fact that the request's facts field claims (List 2760).

    macos sends the step to the one macOS target, so the queue proves it. linux-only keeps the step on the Linux
    machines and names none of them, so it needs no proof (L2602 part a, producer 11:22).
    """
    facts = request.identity.facts
    if "macos" in facts:
        return target_config.StepFact.MACOS
    if "linux-only" in facts:
        return target_config.StepFact.LINUX_ONLY
    return None


def field_route(request: wire.PlacementRequest) -> target_config.StepRoute:
    """The route that the facts field gives; no caller names a machine (List 2760, L2602 part a).

    A gate's candidates hold its targets, so its route names no machine.
    """
    if request.identity.gate_targets is not None:
        return target_config.ANY_ELIGIBLE_TARGET
    if request.constraints.command_kind == placement.HAND_MADE_KIND and isinstance(request.route, target_config.LocalRequired):
        # hand_made sends a local route when its checks found that no other machine can take the run (L5798).
        return request.route
    candidates = request.constraints.candidates
    if ("linux-only" in request.identity.facts and candidates
            and all(candidate.destination.provider == "local" for candidate in candidates)):
        # The queue kept only the Linux machines; when the local machine is the only one, the step keeps the local
        # route and its reason, so another unit's natedev hold does not stop it (L2602 part a).
        return target_config.LocalRequired(target_config.LINUX_ONLY_LOCAL_REASON)
    if admit_only(request):
        # An admit shows the route that an AdmitRequest shows: no new text (L5641).
        return admission_records.DIRECT_CARGO
    if writes_tree(request):
        return target_config.WRITES_TREE
    if "macos" in request.identity.facts:
        return target_config.MAC_ONLY
    # The page shows the fixed local reason when the configuration excludes every other machine.
    return placement.constrained_step_route(target_config.ANY_ELIGIBLE_TARGET, request.constraints)


def unreadable_step(request: wire.PlacementRequest) -> str:
    """Why the queue cannot read the step's configuration from the request, or empty when it can (producer 22:29, K3).

    The queue reads the configuration from the step's repository and command kind. Without them the request keeps
    the caller's own exclusions, so a caller could leave out a machine. A read error of the queue's own files is not here.
    """
    constraints = request.constraints
    repository = Path(constraints.repository)
    if not repository.is_absolute():
        return "its repository path is not absolute"
    if not repository.is_dir():
        return "its repository is not a folder"
    return ""


def unreadable_refusal(why: str, role: NotProducer) -> str:
    return f"{wire.NAMED_MACHINES_RULE} The queue cannot read this step's configuration: {why}, and the caller is {role.reason}."


def writes_tree(request: wire.PlacementRequest) -> bool:
    """True when the step writes the tree (cargo fmt, a --fix repair): it runs on natedev, also in a pinned run."""
    return "tree-write" in request.identity.facts and target_config.command_writes_tree(request.constraints.command)


def admit_only(request: wire.PlacementRequest) -> bool:
    """True for the check-once admit of a cargo wrapper step: an admit is a request of a process on its own machine.

    The wait of the step can run only a local grant, as for the AdmitRequest that it replaces (L5641). No caller names
    a machine: the request kind gives the local machine.
    """
    return (isinstance(request.local, wire.LocalAdmissionContext) and request.local.admit_only
            and request.identity.gate_targets is None)


def local_machine() -> str:
    """The machine that runs the queue: a local route of the caller's own choice names it."""
    return target_config.local_target().name


def pinned_request(request: wire.PlacementRequest, permission: wire.MachinePermission
                   ) -> wire.PlacementRequest | wire.Refused:
    """The request of a permitted run that asks for nothing: only the permitted machine is a candidate (List 2602)."""
    constraints = request.constraints
    candidates = tuple(candidate for candidate in constraints.candidates
                       if candidate.destination.target == permission.machine)
    if not candidates:
        return wire.Refused(f"producer {permission.producer} pinned this run to {permission.machine}, "
                            + "and this step cannot run there")
    return replace(request, route=permission_route(permission), constraints=replace(
        constraints, candidates=candidates, selection=placement.PinnedHost(permission.machine)))


def offers_mac(request: wire.PlacementRequest) -> bool:
    """True when one of the candidates is a macOS target."""
    return any(candidate.destination.provider == "mac" for candidate in request.constraints.candidates)


def permission_route(permission: wire.MachinePermission) -> target_config.StepRoute:
    """The route of a step that a producer pinned: the local machine runs it on the local route; another is a pin."""
    try:
        local = local_machine()
    except target_config.ConfigError:
        # A configuration with no local target has no local route, so the permitted machine is a pin.
        local = ""
    if permission.machine == local:
        return target_config.LocalRequired(f"producer {permission.producer} pinned this run to {permission.machine}")
    return target_config.PinnedTarget(permission.machine)


def fact_refusal(fact: target_config.StepFact, why: str) -> str:
    """The refusal of a step fact that the queue cannot prove; a hand --needs gets this line (List 2602)."""
    return f"{wire.NAMED_MACHINES_RULE} This run asks for {fact}, and the queue cannot prove it: {why}."


def copy_of(copy: Sequence[str], parent: Sequence[str]) -> bool:
    """True when the copy runs the parent's nextest command: the same nextest words, the parent's profile left out."""
    copy_words, parent_words = target_config.cargo_words(copy), target_config.cargo_words(parent)
    if copy_words is None or parent_words is None or copy_words[:2] != ["nextest", "run"] or parent_words[:2] != ["nextest", "run"]:
        return False
    arguments = copy_words[2:]
    return bool(arguments) and parent_words[len(parent_words) - len(arguments):] == arguments


def run_on_chain(run: wire.RunIdentity, peer: int, *, proc: Path) -> bool:
    """True when the run's process is the peer or a parent of it (producer 15:01, point 5).

    The run identity is a field the caller sends; a --run of another run proves nothing for this caller.
    """
    current = peer
    seen: set[int] = set()
    while current > 1 and current not in seen:
        seen.add(current)
        process = _process_stat(proc, current)
        if process is None:
            return False
        if current == run.pid:
            return process.start == run.start_time
        current = process.parent
    return False


def _process_stat(proc: Path, pid: int) -> _ProcessStat | None:
    try:
        head, separator, fields = (proc / str(pid) / "stat").read_bytes().rpartition(b")")
        if not separator:
            return None
        words = fields.split()
        return _ProcessStat(head.partition(b"(")[2].decode(errors="replace"), int(words[1]), words[19].decode("ascii"), int(words[4]))
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        return None


def _session_id(sessions: Path, pid: int, start: str) -> str:
    """The session of a registry record that names this exact process, or empty."""
    path = sessions / f"{pid}.json"
    if not path.is_file():
        return ""
    record = session_records.read_session(path)
    if (isinstance(record, session_records.UnreadableSessionRecord) or record["pid"] != pid
            or record.get("procStart", "") != start or session_records.headless(record)):
        return ""
    try:
        return str(staff.native_id(record["sessionId"]))
    except staff.StaffRefused:
        return ""


def _role(row: staff.StaffRow | None, missing: str) -> CallerRole:
    if row is None:
        return NotProducer(missing)
    if row.kind != "producer":
        return NotProducer(f"the {row.kind} {row.name}", permission_holder(row), session_id=str(row.current_session),
                           staff_id=str(row.id))
    return ProducerCaller(row.name)


def _detached_role(path: str, chain: dict[int, str], owner: MemberReader) -> staff.StaffRow | NotProducer:
    """Check the supervisor and the run folder before accepting the staff ID."""
    if not path:
        return NotProducer("no Claude session on its process chain")
    try:
        record = detached_run_record.read_detached_record_if_present(Path(path))
    except (SystemExit, worker_lifecycle.WorkerStateUnreadable):
        record = None
    if record is None:
        return NotProducer("a detached run with no readable run record")
    started = record.get("supervisor_started", "")
    if not started or chain.get(record["pid"]) != started:
        return NotProducer("a detached run whose supervisor is not on its process chain")
    row = owner(record["staff_id"])
    if row is not None and not _in_own_run_folder(Path(path), row, owner):
        return NotProducer("a detached run whose record is not in the run folder of its staff row")
    return row or NotProducer("a detached run with no staff row")


def _in_own_run_folder(path: Path, row: staff.StaffRow, owner: MemberReader) -> bool:
    """True when the record is in the detached runs folder of the row's open run or of its staff folder (producer 15:01, point 4).

    The environment value is the caller's own; only a record in a folder of the row names that row.
    A run that started with no open run keeps its record in the staff folder, also after an open run starts.
    The staff folder does not count for a producer: no tool starts a director run for one, so a record there is forged.
    A worker's detached run can keep its record in the open run folder of its unit, the row it reports to (List 2762).
    The staff folder of the unit does not count for a worker.
    """
    holders = [row]
    if row.kind == "worker" and isinstance(row.parent, staff.ReportsTo):
        parent = owner(str(row.parent.id))
        if parent is not None:
            holders.append(parent)
    folders = [holder.run.path for holder in holders if isinstance(holder.run, staff.OpenRun)]
    if row.kind != "producer":
        folders.append(unit_runs.staff_run_folder(str(row.id)))
    try:
        record = path.resolve().parent
        return any(record == (folder / worker_lifecycle.DETACHED_RUNS_DIR).resolve() for folder in folders)
    except OSError:
        return False


def in_service(pid: int, *, proc: Path, cgroup: str = NIGHTLY_CGROUP) -> bool:
    """True when the process's cgroup is exactly this one; another tree, a look-alike name or a scope below it is not."""
    try:
        lines = (proc / str(pid) / "cgroup").read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    return f"0::{cgroup}" in lines


def caller_role(pid: int, *, proc: Path, sessions: Path, member: MemberReader, owner: MemberReader) -> CallerRole:
    """Walk up from the peer process to the first Claude session or detached run and read its staff kind.

    `member` reads a row by its current session; `owner` reads a row by its staff id.
    A caller that is not a producer also gets the Mac job fact of its cgroup (List 2602).
    """
    caller = _walk(pid, proc=proc, sessions=sessions, member=member, owner=owner)
    role = caller if isinstance(caller, NotProducer) else _role(
        caller if isinstance(caller, staff.StaffRow) else None, "no Claude session on its process chain")
    if isinstance(role, NotProducer) and (in_service(pid, proc=proc)
                                           or in_service(pid, proc=proc, cgroup=FOLDER_SWEEP_CGROUP)):
        return replace(role, mac_job=True)
    return role


def _walk(pid: int, *, proc: Path, sessions: Path, member: MemberReader, owner: MemberReader,
          check_terminal: bool = False) -> HoldCaller:
    current = pid
    chain: dict[int, str] = {}
    lineage: list[tuple[str, Mapping[str, str], bool]] = []
    detached = ""
    caller_environment_readable = True
    codex_thread = ""
    while current > 1 and current not in chain:
        process = _process_stat(proc, current)
        if process is None:
            return NotProducer("a process that is gone or unreadable")
        chain[current] = process.start
        codex = process.name.startswith(CODEX_PROCESS_PREFIX)
        if codex and not check_terminal:
            return NotProducer("a Codex worker")
        try:
            session = "" if codex else _session_id(sessions, current, process.start)
        except (OSError, ValueError) as error:
            return NotProducer(f"unproved: the session registry is unreadable ({error})")
        if session:
            return member(session) or NotProducer("a session with no staff row")
        folder = proc / str(current)
        try:
            entries = (folder / "environ").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            # A login process or the user manager can hide its environment.
            entries = []
            if current == pid:
                caller_environment_readable = False
        environment: dict[str, str] = {}
        for entry in entries:
            name, separator, value = entry.partition("=")
            if separator:
                environment[name] = value
        if check_terminal:
            codex_thread = codex_thread or environment.get("CODEX_THREAD_ID", "")
            if codex:
                row = member(codex_thread) if codex_thread else None
                return row or NotProducer("a Codex worker")
        detached = detached or environment.get(DETACHED_RECORD_ENVIRONMENT, "")
        if check_terminal:
            lineage.append((process.name, environment, process.tty != 0))
        current = process.parent
    if check_terminal and caller_environment_readable and current == 1 and user_terminal(lineage):
        return UserTerminal()
    return _detached_role(detached, chain, owner)


def hold_caller(members: staff.StaffSnapshot, *, proc: Path = PROC_ROOT) -> HoldCaller:
    """Use the actual caller. The audit command's --proc-root cannot select this tree."""
    return _walk(os.getpid(), proc=proc, sessions=sessions_directory(), member=members.by_current_session,
                 owner=lambda key: members.by_id(staff.StaffId(key)), check_terminal=True)


def _agent_process(name: str) -> bool:
    return name.startswith(("claude", CODEX_PROCESS_PREFIX))


def below_editor(pid: int, *, proc: Path, sessions: Path, editor: Path) -> bool:
    """A process above this one runs the editor program, with no agent between them. A doubt gives False.

    The check reads the program file and not the name, so a program with the same name is not the editor.
    It reads no variable: an editor that an agent opened keeps the variables of that agent.
    """
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        process = _process_stat(proc, pid)
        if process is None or _agent_process(process.name):
            return False
        try:
            if _session_id(sessions, pid, process.start):
                return False
            program = os.readlink(proc / str(pid) / "exe")
        except (OSError, ValueError):
            return False
        if program.removesuffix(REPLACED_PROGRAM) == str(editor):
            return True
        pid = process.parent
    return False


def user_command(pid: int, start: str, *, proc: Path, sessions: Path, editor: Path = ZED_PROGRAM) -> bool:
    """The user started this command at a terminal with no agent above it, or in the editor. A doubt gives False."""
    process = _process_stat(proc, pid)
    if process is None or process.start != start:
        return False
    caller = _walk(pid, proc=proc, sessions=sessions, member=lambda _: None, owner=lambda _: None, check_terminal=True)
    return isinstance(caller, UserTerminal) or below_editor(pid, proc=proc, sessions=sessions, editor=editor)


def local_caller_role(pid: int, proc: Path) -> CallerRole:
    """Read the live session registry and staff record."""
    try:
        members = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        return NotProducer(f"unproved: the staff record is unreadable ({error})")
    return caller_role(pid, proc=proc, sessions=sessions_directory(), member=members.by_current_session,
                       owner=lambda staff_id: members.by_id(staff.StaffId(staff_id)))
