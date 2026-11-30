"""Only a showrunner session can ask the queue for a run on named machines (List 845).

The kernel names the peer process of each request. The service walks the parent
chain from that process to the Claude session that started it, and the staff
record gives the session's kind. A caller cannot change its parent chain, so a
flag or an environment value of the caller proves nothing here.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.build_queue import admission_wire as wire
from scripts.build_targets import target_config
from scripts.lib.session_paths import sessions_directory
from scripts.message import session_records
from scripts.production import staff

# Codex names its processes codex and codex-code-mode; a worker runs below them.
CODEX_PROCESS_PREFIX = "codex"


@dataclass(frozen=True)
class ShowrunnerCaller:
    """A showrunner session started the request."""

    name: str


@dataclass(frozen=True)
class NotShowrunner:
    """No showrunner session is proved for the request."""

    reason: str


type CallerRole = ShowrunnerCaller | NotShowrunner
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
    if isinstance(request, wire.PlacementRequest) and isinstance(request.route, target_config.PinnedTarget):
        return (request.route.target,)
    return ()


def refusal(machines: tuple[str, ...], role: NotShowrunner) -> str:
    return (f"named machines ({', '.join(machines)}) need a showrunner; the caller is {role.reason}. "
            + "Ask your showrunner for this run.")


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


def caller_role(pid: int, *, proc: Path, sessions: Path, member: MemberReader) -> CallerRole:
    """Walk up from the peer process to the first Claude session and read its staff kind."""
    current = pid
    seen: set[int] = set()
    # The walk ends at init; the seen set stops a parent loop in an unreadable or changing tree.
    while current > 1 and current not in seen:
        seen.add(current)
        process = _process_stat(proc, current)
        if process is None:
            return NotShowrunner("a process that is gone or unreadable")
        if process.name.startswith(CODEX_PROCESS_PREFIX):
            return NotShowrunner("a Codex worker")
        if session := _session_id(sessions, current, process.start):
            row = member(session)
            if row is None:
                return NotShowrunner("a session with no staff row")
            if row.kind != "showrunner":
                return NotShowrunner(f"the {row.kind} {row.name}")
            return ShowrunnerCaller(row.name)
        current = process.parent
    return NotShowrunner("no Claude session on its process chain")


def local_caller_role(pid: int, proc: Path) -> CallerRole:
    """Read the live session registry and staff record."""
    try:
        members = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        return NotShowrunner(f"unproved: the staff record is unreadable ({error})")
    return caller_role(pid, proc=proc, sessions=sessions_directory(), member=members.by_current_session)
