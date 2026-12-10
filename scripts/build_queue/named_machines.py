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

from collections.abc import Callable
from dataclasses import dataclass, replace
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
# The installed scripts of the Mac jobs that the code starts; each needs macOS by its job (List 2602).
INSTALL_ROOT = Path(__file__).resolve().parents[2]
MAC_QUEUE_RUN = INSTALL_ROOT / "scripts/mac_test/mac_queue_run.py"
MAC_SMOKE = INSTALL_ROOT / "scripts/production/mac_run.sh"
# The Mac command of the folder sweep; sweep.py sends it through mac_queue_run.py.
MAC_FOLDER_SWEEP = ("/bin/zsh", "-c", '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lint/sweep.py" --unused-folders')


@dataclass(frozen=True)
class ProducerCaller:
    """A producer session started the request."""

    name: str


@dataclass(frozen=True)
class NotProducer:
    """No producer session is proved for the request.

    member_id names the caller's staff row when the chain proves one; a producer permission can be held by it (List 2602).
    mac_job is true when the chain runs a Mac job of the code: the nightly service, the Mac smoke or the Mac folder sweep.
    """

    reason: str
    member_id: str = ""
    mac_job: bool = False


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


def requested_machines(request: wire.Request) -> tuple[str, ...]:
    """The machines the caller chose, or none when the code and the configuration choose (List 2602).

    A pin and a local route of the caller's own choice name a machine. A step fact (macOS, Linux-only code,
    this host), a tree write and a local route that the configuration made are the code's choice.
    """
    if isinstance(request, (wire.PlacementRequest, wire.AdmitRequest)):
        targets = request.identity.gate_targets
        if targets is not None and targets.caller_supplied:
            return targets.names
    if not isinstance(request, wire.PlacementRequest):
        return ()
    route = request.route
    if isinstance(route, target_config.PinnedTarget):
        return (route.target,)
    if isinstance(route, target_config.LocalRequired) and not _local_by_code(request):
        return (local_machine(),)
    return ()


def _local_by_code(request: wire.PlacementRequest) -> bool:
    """True when the code keeps the step on natedev: a tree write, or a configuration that excludes every other machine.

    A false configuration claim gains nothing: the queue reads the other machines again at each pass.
    """
    route = request.route
    if request.local_from_configuration or (isinstance(route, target_config.LocalRequired)
                                            and target_config.local_reason_from_facts(route.reason)):
        return True
    return route == target_config.WRITES_TREE and target_config.command_writes_tree(request.constraints.command)


def local_machine() -> str:
    """The machine that runs the queue: a local route of the caller's own choice names it."""
    from scripts.build_targets import build_targets

    return build_targets.local_target().name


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


def linux_only_after_mac(target: str, constraints: placement.PlacementConstraints) -> bool:
    """True when the macOS target skips Linux-only code of the package: the queue's own natedev-coverage check."""
    from scripts.build_targets import build_targets
    from scripts.lib import conf

    try:
        registry = conf.read("build_targets")
        targets = {item.name: item for item in target_config.read_targets(configuration=registry)}
        return target in build_targets.local_followup_targets(constraints, targets, Path(constraints.repository),
                                                                 constraints.package)
    except (OSError, conf.Unusable):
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
        return NotProducer(f"the {row.kind} {row.name}", permission_holder(row))
    return ProducerCaller(row.name)


def _installed(word: str, script: Path) -> bool:
    return word.startswith("/") and Path(word).resolve() == script


def _mac_job(proc: Path, pid: int) -> bool:
    """True when the process is the installed mac_queue_run.py for the Mac smoke or the Mac folder sweep (List 2602)."""
    try:
        words = [word.decode() for word in (proc / str(pid) / "cmdline").read_bytes().split(b"\0")[:-1]]
    except (OSError, UnicodeDecodeError):
        return False
    script = next((index for index, word in enumerate(words) if _installed(word, MAC_QUEUE_RUN)), None)
    if script is None:
        return False
    rest = words[script + 1:]
    end = rest.index("--") if "--" in rest else len(rest)
    if tuple(rest[end + 1:]) == MAC_FOLDER_SWEEP:
        return True
    options = rest[:end]
    return any(word == "--lifecycle-script" and _installed(value, MAC_SMOKE)
               for word, value in zip(options, options[1:]))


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
    return _role(owner(record["staff_id"]), "a detached run with no staff row")


def in_service(pid: int, *, proc: Path, service: str = NIGHTLY_SERVICE) -> bool:
    """True when the process's cgroup is this systemd service; a look-alike name or a scope below it is not."""
    try:
        lines = (proc / str(pid) / "cgroup").read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    return any(line.startswith("0::") and line.rpartition("/")[2] == service for line in lines)


def caller_role(pid: int, *, proc: Path, sessions: Path, member: MemberReader, owner: MemberReader) -> CallerRole:
    """Walk up from the peer process to the first Claude session or detached run and read its staff kind.

    `member` reads a row by its current session; `owner` reads a row by its staff id.
    A caller that is not a producer also gets the Mac job fact of the processes walked (List 2602).
    """
    role, chain = _walk(pid, proc=proc, sessions=sessions, member=member, owner=owner)
    if isinstance(role, NotProducer) and (in_service(pid, proc=proc) or any(_mac_job(proc, item) for item in chain)):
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
