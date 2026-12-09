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
from dataclasses import dataclass
from pathlib import Path
import os

from scripts.agents import detached_run_record, worker_lifecycle
from scripts.build_queue import admission_wire as wire
from scripts.build_targets import target_config
from scripts.lib.session_paths import sessions_directory
from scripts.message import session_records
from scripts.production import staff
from scripts.production.nightly_schedule import NIGHTLY_UNIT

# Codex names its processes codex and codex-code-mode; a worker runs below them.
CODEX_PROCESS_PREFIX = "codex"
# detached_runs sets this in the command environment of each detached run.
DETACHED_RECORD_ENVIRONMENT = "UNIT_DETACHED_RECORD"
# The Mac queue route passes List 845 only from this tree's mac_queue_run.py. The live service runs from the installed tree.
MAC_QUEUE_RUN = Path(__file__).resolve().parents[1] / "mac_test" / "mac_queue_run.py"
# Only the nightly timer runs the Mac queue route with no producer. A session process is never in its cgroup.
NIGHTLY_SERVICE = f"{NIGHTLY_UNIT}.service"
# Python options that take the next word as their value.
_PYTHON_VALUE_OPTIONS = frozenset("WX")


@dataclass(frozen=True)
class ProducerCaller:
    """A producer session started the request."""

    name: str


@dataclass(frozen=True)
class NotProducer:
    """No producer session is proved for the request.

    member_id names the caller's staff row when the chain proves one; a producer permission can be held by it (List 2602).
    """

    reason: str
    member_id: str = ""


type CallerRole = ProducerCaller | NotProducer
type MemberReader = Callable[[str], staff.StaffRow | None]


@dataclass(frozen=True)
class _ProcessStat:
    name: str
    parent: int
    start: str


def requested_machines(request: wire.Request) -> tuple[str, ...]:
    """The machine names the caller chose, or none when the queue chooses from the configuration."""
    if isinstance(request, (wire.PlacementRequest, wire.AdmitRequest)):
        targets = request.identity.gate_targets
        if targets is not None:
            return targets.names if targets.caller_supplied else ()
    # A Mac queue route names the Mac too; the service lets it pass only when runs_mac_queue_run proves its source.
    if isinstance(request, wire.PlacementRequest) and isinstance(request.route, target_config.PinnedTarget):
        return (request.route.target,)
    return ()


def refusal(machines: tuple[str, ...], role: NotProducer) -> str:
    return (f"{wire.NAMED_MACHINES_RULE} Only a producer can authorize a named machine; ask your producer. "
            + f"This run names {', '.join(machines)}, and the caller is {role.reason}.")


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
        return NotProducer(f"the {row.kind} {row.name}", str(row.id))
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
    return _role(owner(record["staff_id"]), "a detached run with no staff row")


def _python_script(proc: Path, pid: int) -> Path | None:
    """The script file that a Python command line runs, or None for -c, -m, stdin or an unreadable process."""
    try:
        words = [word.decode() for word in (proc / str(pid) / "cmdline").read_bytes().split(b"\0") if word]
    except (OSError, UnicodeDecodeError):
        return None
    index = 1
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        word = words[index]
        index += 1
        if word == "--":
            break
        if word.startswith("--"):
            index += word == "--check-hash-based-pycs"
            continue
        for position, letter in enumerate(word[1:], 1):
            if letter in "cm":
                return None
            if letter in _PYTHON_VALUE_OPTIONS:
                index += position == len(word) - 1
                break
    if index >= len(words) or words[index] == "-":
        return None
    script = Path(words[index])
    if not script.is_absolute():
        try:
            script = Path(os.readlink(proc / str(pid) / "cwd")) / script
        except OSError:
            return None
    return script.resolve()


def runs_mac_queue_run(pid: int, *, proc: Path, script: Path = MAC_QUEUE_RUN) -> bool:
    """True when the peer process or a parent on its chain runs this tree's mac_queue_run.py.

    The client flag alone proves nothing: a caller can set it. The parent chain is the proof, as for the caller role.
    """
    current = pid
    seen: set[int] = set()
    while current > 1 and current not in seen:
        seen.add(current)
        process = _process_stat(proc, current)
        if process is None:
            return False
        if _python_script(proc, current) == script:
            return True
        current = process.parent
    return False


def in_service(pid: int, *, proc: Path, service: str = NIGHTLY_SERVICE) -> bool:
    """True when the process's cgroup is this systemd service; a look-alike name or a scope below it is not."""
    try:
        lines = (proc / str(pid) / "cgroup").read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    return any(line.startswith("0::") and line.rpartition("/")[2] == service for line in lines)


def nightly_mac_queue_run(pid: int, *, proc: Path) -> bool:
    """True when the nightly service runs this tree's mac_queue_run.py on the peer's chain."""
    return in_service(pid, proc=proc) and runs_mac_queue_run(pid, proc=proc)


def caller_role(pid: int, *, proc: Path, sessions: Path, member: MemberReader, owner: MemberReader) -> CallerRole:
    """Walk up from the peer process to the first Claude session or detached run and read its staff kind.

    `member` reads a row by its current session; `owner` reads a row by its staff id.
    """
    current = pid
    chain: dict[int, str] = {}
    # The walk ends at init; the chain stops a parent loop in an unreadable or changing tree.
    while current > 1 and current not in chain:
        process = _process_stat(proc, current)
        if process is None:
            return NotProducer("a process that is gone or unreadable")
        chain[current] = process.start
        if process.name.startswith(CODEX_PROCESS_PREFIX):
            return NotProducer("a Codex worker")
        try:
            session = _session_id(sessions, current, process.start)
        except (OSError, ValueError) as error:
            # A failed read refuses this caller only; the service keeps serving.
            return NotProducer(f"unproved: the session registry is unreadable ({error})")
        if session:
            return _role(member(session), "a session with no staff row")
        current = process.parent
    return _detached_role(proc, chain, owner)


def local_caller_role(pid: int, proc: Path) -> CallerRole:
    """Read the live session registry and staff record."""
    try:
        members = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        return NotProducer(f"unproved: the staff record is unreadable ({error})")
    return caller_role(pid, proc=proc, sessions=sessions_directory(), member=members.by_current_session,
                       owner=lambda staff_id: members.by_id(staff.StaffId(staff_id)))
