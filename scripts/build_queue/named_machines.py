"""Only a producer session can ask the queue for a run on named machines (List 845, List 2602).

The kernel names the peer process of each request. The service walks the parent
chain from that process to the Claude session that started it, and the staff
record gives the session's kind. A caller cannot change its parent chain, so a
flag or an environment value of the caller proves nothing here.

A detached run has no session on its chain: its supervisor left the starting
session. Its run record names the staff row that started it. The record counts
only when its supervisor process is on the caller's chain.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re

from scripts.agents import detached_run_record, worker_lifecycle
from scripts.build_queue import admission_wire as wire
from scripts.build_queue import placement
from scripts.build_targets import target_config
from scripts.lib.session_paths import sessions_directory
from scripts.message import session_records
from scripts.production import staff
from scripts.production.nightly_schedule import NIGHTLY_UNIT

# A natedev permission given as a reservation never ends its purpose; a Mac hold keeps tests off the Mac (user, 2026-10-18).
RESERVATION_WORDS = re.compile(
    r"(^|[^a-z])(reserve|reserved|reservation|hold|holds|held|blocked|claim|claims|busy|showrunner|ruling)([^a-z]|$)")
# Codex names its processes codex and codex-code-mode; a worker runs below them.
CODEX_PROCESS_PREFIX = "codex"
# detached_runs sets this in the command environment of each detached run.
DETACHED_RECORD_ENVIRONMENT = "UNIT_DETACHED_RECORD"
# The nightly timer's service. A session process is never in its cgroup.
NIGHTLY_SERVICE = f"{NIGHTLY_UNIT}.service"
# The full cgroup of the nightly run: a unit of this user's manager, the user the queue runs as (bob 17:00).
NIGHTLY_CGROUP = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/{NIGHTLY_SERVICE}"
# The full cgroup of the folder sweep: a system unit; its Mac command needs macOS by its job (List 2602).
FOLDER_SWEEP_CGROUP = "/system.slice/build-folder-sweep.service"
# The verify script and the hand made command: each sets the command kind of its steps in its code (bob 00:54, point 1).
VERIFY_SCRIPT = "scripts/direct/verify.sh"
HAND_MADE_SCRIPT = "scripts/production/hand_made.py"
# The exclusions of a failed read of the queue's own files; a failed read proves no local claim (bob 00:54, point 4).
READ_FAILURES = frozenset({"state unreadable", "mac_linux_settings_unreadable"})
# The command kind of the first cargo word, for a step whose command words decide it.
_CARGO_KINDS = {"nextest": "test", "test": "test", "clippy": "lint", "mend": "lint", "check": "check", "doc": "doc",
                "build": "build"}


@dataclass(frozen=True)
class ProducerCaller:
    """A producer session started the request."""

    name: str


@dataclass(frozen=True)
class NotProducer:
    """No producer session is proved for the request.

    member_id names the caller's staff row when the chain proves one; a producer permission can be held by it (List 2602).
    mac_job is true when the caller is in the full cgroup of a service with a Mac job: the nightly run or the folder sweep.
    The full path is compared, so a unit of the same name in another tree is not a Mac job (bob 17:00).
    Root sets the system cgroup of the folder sweep. The user can start a unit in its own tree, so the nightly proof
    holds against our tools' flags, arguments and fields, not against a process that forges its unit on purpose.
    The Mac smoke has no such service, so it needs a producer's permission (bob, 16:20).
    session_id is the current session of that staff row, read from the staff record and not from the request.
    """

    reason: str
    member_id: str = ""
    mac_job: bool = False
    session_id: str = ""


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


# Each placement request sends its command kind (List 2760).
NO_COMMAND_KIND = f"{wire.NAMED_MACHINES_RULE} The request sends no command kind, and the queue reads no kind from a step name."

type FixedReading = Mapping[str, placement.AllowedHost | placement.FixedExclusion]
# No selection pin that the queue proved itself.
NO_PINS: frozenset[str] = frozenset()


def requested_machines(request: wire.Request, reading: FixedReading | None = None,
                       proved_pins: frozenset[str] = NO_PINS) -> tuple[str, ...]:
    """The machines the caller chose, or none when the code and the configuration choose (List 2602).

    The asked field holds the caller's own word (List 2760); a route never names a machine.
    The facts field (macOS, Linux-only code, a tree write) is the code's choice, and the queue proves it.
    `reading` is the queue's own reading of the configuration for this step (bob 15:01, point 3). The candidates
    come from the caller's reading, and a caller's CONF_DIR can change that reading.
    A step on the configured order whose candidates leave out a machine that the queue allows names the machines it kept.
    A step that keeps only targets outside the reading (the Hana GPU targets of --gpu-targets) is the code's choice.
    An empty reading (the queue cannot read the step's repository) proves nothing either way.
    A selection pin names its machine (offload.py, copy_watch.py), unless the queue proved
    the pin itself (`proved_pins`). A candidate with the caller's own settings file names its machine (bob 22:29, K3).
    """
    if isinstance(request, (wire.PlacementRequest, wire.AdmitRequest)) and isinstance(request.identity.asked, wire.AskedMachines):
        return request.identity.asked.names
    if not isinstance(request, wire.PlacementRequest):
        return ()
    selection = request.constraints.selection
    if isinstance(selection, placement.PinnedHost) and selection.target not in proved_pins:
        return (selection.target,)
    # A gate's scaler candidate keeps its settings file; the queue reads the AWS switch at each pass.
    explicit = tuple(dict.fromkeys(
        candidate.destination.target for candidate in request.constraints.candidates
        if isinstance(candidate.settings, placement.ExplicitProviderSettings) and candidate.destination.provider != "scaler"))
    if explicit and request.identity.gate_targets is None:
        return explicit
    if (reading and isinstance(field_route(request), target_config.AnyEligibleTarget)
            and isinstance(request.constraints.selection, placement.ConfiguredOrder)
            and request.identity.gate_targets is None):
        kept = tuple(dict.fromkeys(candidate.destination.target for candidate in request.constraints.candidates))
        # The reading leaves out the Hana GPU targets; a --gpu-targets step keeps only those, as the code chose.
        if (any(target in reading for target in kept)
                and any(isinstance(eligibility, placement.AllowedHost) and target not in kept
                        for target, eligibility in reading.items())):
            return kept
    return ()


def request_fact(request: wire.PlacementRequest) -> target_config.StepFact | None:
    """The step fact that the request's facts field claims, which the queue proves (List 2760)."""
    facts = request.identity.facts
    # A Mac-only selection claims macOS until the queue makes the selection (List 2760 phase C).
    if "macos" in facts or isinstance(request.constraints.selection, placement.MacOnlyHost):
        return target_config.StepFact.MACOS
    if "linux-only" in facts:
        return target_config.StepFact.LINUX_ONLY
    return None


def field_route(request: wire.PlacementRequest) -> target_config.StepRoute:
    """The route that the asked and facts fields give; the queue reads no route from the caller (List 2760).

    A gate's candidates hold its targets, so its route names no machine.
    """
    if request.identity.gate_targets is not None:
        return target_config.ANY_ELIGIBLE_TARGET
    facts, asked = request.identity.facts, request.identity.asked
    if "linux-only" in facts:
        return target_config.LocalRequired(target_config.step_fact_local_reason(frozenset({target_config.StepFact.LINUX_ONLY})))
    if writes_tree(request):
        return target_config.WRITES_TREE
    names = asked.names if isinstance(asked, wire.AskedMachines) else ()
    if len(names) == 1 and names[0] in local_machines():
        # The caller's own reason (a producer's pin) is the text the Builds page shows.
        route = request.route
        return route if isinstance(route, target_config.LocalRequired) else target_config.LOCAL_CALLER
    if "macos" in facts:
        return target_config.MAC_ONLY
    if len(names) == 1:
        return target_config.PinnedTarget(names[0])
    # The page shows the fixed local reason when the configuration excludes every other machine.
    return placement.constrained_step_route(target_config.ANY_ELIGIBLE_TARGET, request.constraints)


def unreadable_step(request: wire.PlacementRequest) -> str:
    """Why the queue cannot read the step's configuration from the request, or empty when it can (bob 22:29, K3).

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


def only_local(reading: FixedReading) -> bool:
    """True when the reading allows no machine but natedev, and no exclusion is a failed read of the queue's files.

    An empty reading or a failed read proves no local claim (bob 00:54, point 4). A configuration with no local
    target has no natedev, so it proves none either: a Mac-only guest still places its Mac steps.
    """
    try:
        local = local_machine()
    except target_config.ConfigError:
        return False
    return not any(target != local
                   and (isinstance(eligibility, placement.AllowedHost) or eligibility.reason in READ_FAILURES)
                   for target, eligibility in reading.items())


def unproved_fields(request: wire.PlacementRequest, peer: int, *, proc: Path) -> str:
    """Why the queue cannot prove the command kind or the repository that its reading used, or empty (bob 00:54, point 1).

    A reading that keeps a step on natedev holds only when its inputs come from a source the caller cannot write.
    The repository must be a configured repository. The command kind must be the kind of the command words, or a
    kind that the code on the caller's process chain sets: the verify call's own verbs, or a hand made run.
    """
    from scripts.lib import build_folders

    constraints = request.constraints
    try:
        word = build_folders.repo_word(Path(constraints.repository))
        known = word in build_folders.verified_main_checkouts()
    except (OSError, ValueError, build_folders.InvalidFolderForm):
        known = False
    if not known:
        return "its repository is not a configured repository"
    kind = constraints.command_kind
    words = target_config.cargo_words(constraints.command)
    if words and _CARGO_KINDS.get(words[0]) == kind:
        return ""
    for command in _chain_commands(peer, proc):
        if kind in verify_verbs(command) or kind == placement.HAND_MADE_KIND and _runs(command, HAND_MADE_SCRIPT):
            return ""
    return f"its command kind {kind} is not the kind of its command words or of the code on its process chain"


def verify_verbs(command: Sequence[str]) -> frozenset[str]:
    """The verbs of a verify call: the first word after the script and its options, and each word after a lone +."""
    index = next((index for index, word in enumerate(command) if word.endswith(VERIFY_SCRIPT)), -1)
    if index < 0:
        return frozenset()
    words = list(command[index + 1:])
    if words[:1] == ["--session-dir"]:
        words = words[2:]
    verbs: set[str] = set(words[0].split(",")) if words else set()
    verbs.update(words[position + 1] for position, word in enumerate(words[:-1]) if word == "+")
    return frozenset(verbs)


def _runs(command: Sequence[str], script: str) -> bool:
    return any(word.endswith(script) for word in command[:3])


def _chain_commands(peer: int, proc: Path) -> Iterator[tuple[str, ...]]:
    """The command words of the peer and each parent up to init; an unreadable process ends the walk."""
    current = peer
    seen: set[int] = set()
    while current > 1 and current not in seen:
        seen.add(current)
        process = _process_stat(proc, current)
        if process is None:
            return
        try:
            words = (proc / str(current) / "cmdline").read_bytes().split(b"\0")
        except OSError:
            return
        yield tuple(word.decode(errors="replace") for word in words if word)
        current = process.parent


def writes_tree(request: wire.PlacementRequest) -> bool:
    """True when the step writes the tree (cargo fmt, a --fix repair): it runs on natedev, also in a pinned run."""
    return "tree-write" in request.identity.facts and target_config.command_writes_tree(request.constraints.command)


def local_machine() -> str:
    """The machine that runs the queue: a local route of the caller's own choice names it."""
    return target_config.local_target().name


def local_machines() -> tuple[str, ...]:
    """The configured local targets; a configuration with none has no local machine to ask for."""
    return tuple(target.name for target in target_config.read_targets() if isinstance(target, target_config.LocalTarget))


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


def permission_route(permission: wire.MachinePermission) -> target_config.StepRoute:
    """The route of a step that a producer pinned: the local machine runs it on the local route; another is a pin."""
    if permission.machine == local_machine():
        return target_config.LocalRequired(f"producer {permission.producer} pinned this run to {permission.machine}")
    return target_config.PinnedTarget(permission.machine)


def refusal(machines: tuple[str, ...], role: NotProducer) -> str:
    return f"{wire.NAMED_MACHINES_RULE} This run asks for {', '.join(machines)}, and the caller is {role.reason}."


def fact_refusal(fact: target_config.StepFact, why: str) -> str:
    """The refusal of a step fact that the queue cannot prove; a hand --needs gets this line (List 2602)."""
    return f"{wire.NAMED_MACHINES_RULE} This run asks for {fact}, and the queue cannot prove it: {why}."


def fact_machine(fact: target_config.StepFact) -> str:
    """The machine a step fact sends a step to; a producer's permission for that machine also allows the fact."""
    return target_config.MAC_TARGET if fact == target_config.StepFact.MACOS else local_machine()


def copy_of(copy: Sequence[str], parent: Sequence[str]) -> bool:
    """True when the copy runs the parent's nextest command: the same nextest words, the parent's profile left out."""
    copy_words, parent_words = target_config.cargo_words(copy), target_config.cargo_words(parent)
    if copy_words is None or parent_words is None or copy_words[:2] != ["nextest", "run"] or parent_words[:2] != ["nextest", "run"]:
        return False
    arguments = copy_words[2:]
    return bool(arguments) and parent_words[len(parent_words) - len(arguments):] == arguments


def run_on_chain(run: wire.RunIdentity, peer: int, *, proc: Path) -> bool:
    """True when the run's process is the peer or a parent of it (bob 15:01, point 5).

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
        return _ProcessStat(head.partition(b"(")[2].decode(errors="replace"), int(words[1]), words[19].decode("ascii"))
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
        return NotProducer(f"the {row.kind} {row.name}", permission_holder(row), session_id=str(row.current_session))
    return ProducerCaller(row.name)


def _environment_value(proc: Path, pid: int, name: str) -> str:
    try:
        entries = (proc / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return ""
    prefix = f"{name}=".encode()
    return next((entry[len(prefix):].decode(errors="replace") for entry in entries if entry.startswith(prefix)), "")


def _detached_role(proc: Path, chain: dict[int, str], owner: MemberReader) -> CallerRole:
    """The staff row of the detached run whose supervisor is on this chain."""
    path = next(filter(None, (_environment_value(proc, pid, DETACHED_RECORD_ENVIRONMENT) for pid in chain)), "")
    if not path:
        return NotProducer("no Claude session on its process chain")
    try:
        record = detached_run_record.read_detached_record_if_present(Path(path))
    except (SystemExit, worker_lifecycle.WorkerStateUnreadable):
        record = None
    if record is None:
        return NotProducer("a detached run with no readable run record")
    if chain.get(record["pid"]) != record.get("supervisor_started"):
        return NotProducer("a detached run whose supervisor is not on its process chain")
    row = owner(record["staff_id"])
    if row is not None and not _in_own_run_folder(Path(path), row):
        return NotProducer("a detached run whose record is not in the run folder of its staff row")
    return _role(row, "a detached run with no staff row")


def _in_own_run_folder(path: Path, row: staff.StaffRow) -> bool:
    """True when the record is in the detached runs folder of the row's open run (bob 15:01, point 4).

    The environment value is the caller's own; only a record that the row's run keeps names that row.
    """
    if not isinstance(row.run, staff.OpenRun):
        return False
    try:
        return path.resolve().parent == (Path(row.run.path) / worker_lifecycle.DETACHED_RUNS_DIR).resolve()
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
    role, _ = _walk(pid, proc=proc, sessions=sessions, member=member, owner=owner)
    if isinstance(role, NotProducer) and (in_service(pid, proc=proc)
                                           or in_service(pid, proc=proc, cgroup=FOLDER_SWEEP_CGROUP)):
        return replace(role, mac_job=True)
    return role


def _walk(pid: int, *, proc: Path, sessions: Path, member: MemberReader, owner: MemberReader
          ) -> tuple[CallerRole, dict[int, str]]:
    current = pid
    chain: dict[int, str] = {}
    # The walk ends at init; the chain stops a parent loop in an unreadable or changing tree.
    while current > 1 and current not in chain:
        process = _process_stat(proc, current)
        if process is None:
            return NotProducer("a process that is gone or unreadable"), chain
        chain[current] = process.start
        if process.name.startswith(CODEX_PROCESS_PREFIX):
            return NotProducer("a Codex worker"), chain
        try:
            session = _session_id(sessions, current, process.start)
        except (OSError, ValueError) as error:
            # A failed read refuses this caller only; the service keeps serving.
            return NotProducer(f"unproved: the session registry is unreadable ({error})"), chain
        if session:
            return _role(member(session), "a session with no staff row"), chain
        current = process.parent
    return _detached_role(proc, chain, owner), chain


def local_caller_role(pid: int, proc: Path) -> CallerRole:
    """Read the live session registry and staff record."""
    try:
        members = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        return NotProducer(f"unproved: the staff record is unreadable ({error})")
    return caller_role(pid, proc=proc, sessions=sessions_directory(), member=members.by_current_session,
                       owner=lambda staff_id: members.by_id(staff.StaffId(staff_id)))
