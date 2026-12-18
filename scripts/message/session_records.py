"""Read native Claude session records without staff lookup."""
from __future__ import annotations

import json
import math
import os
import stat
import sys
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Set
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import UUID

from scripts.agents import worker_lifecycle
from scripts.lib import conf
from scripts.lib import process_start as process_probe
from scripts.lib.transcripts import config_dirs as config_dirs, transcript_paths, uncompressed_path
from scripts.lib.session_paths import sessions_directory
from scripts.message import process_identity
from scripts.message.process_identity import process_start as process_start
from scripts.message.relay_identity import RelayIdentity, live_relay_identity, relay_senders_directory

HEADLESS_ENTRYPOINT_PREFIX = "sdk-"
# A session at its prompt: idle, or idle while a background command runs.
INPUT_STATUSES = frozenset({"idle", "shell"})


class SessionRecord(TypedDict):
    pid: int
    sessionId: str
    name: str
    messagingSocketPath: str
    updatedAt: int
    # Older records and callers may omit it; read_session normalizes absence to empty.
    procStart: NotRequired[str]
    # "<tmux session name at start>:@<window>.%<pane>"; empty outside tmux. Only the pane id stays true.
    tmux: str
    # Every name the session had before the one it has now.
    formerNames: list[str]
    # How Claude was started: "cli" for an interactive session, "sdk-cli" for a `claude -p` run.
    # Older records and callers may omit it; read_session normalizes absence to empty.
    entrypoint: NotRequired[str]
    # The conversation's folder, for the exact staff-worktree join. Older records may omit it.
    cwd: NotRequired[str]
    # Older records omit status. The reader converts absence to an empty string.
    status: NotRequired[str]


class UnreadableSessionRecord(Enum):
    FOUND = "unreadable session record"


RegistryEntry = SessionRecord | UnreadableSessionRecord


class RegistryDetails(TypedDict, total=False):
    cwd: str
    kind: str
    status: str


@dataclass(frozen=True)
class RegistryObservation:
    record: SessionRecord
    details: RegistryDetails


@dataclass(frozen=True)
class RegistryRead:
    entries: tuple[RegistryObservation, ...]
    unreadable: tuple[Path, ...]


@dataclass(frozen=True)
class ReadCurrentRegistry:
    """Read the registry for this call."""


CURRENT_REGISTRY = ReadCurrentRegistry()
_liveness_registry = ContextVar[RegistryRead | ReadCurrentRegistry]("liveness_registry", default=CURRENT_REGISTRY)


@contextmanager
def use_registry_for_liveness(registry: RegistryRead) -> Generator[None]:
    """Use this registry for liveness checks that do not supply their own read."""
    token = _liveness_registry.set(registry)
    try:
        yield
    finally:
        _liveness_registry.reset(token)


@dataclass(frozen=True)
class SessionRetryPolicy:
    registry_reads: int
    registry_delay_seconds: float


def retry_policy() -> SessionRetryPolicy:
    """Read the retry policy when a registry operation needs it."""
    settings = conf.read("session_retries")

    def positive_delay(value: str) -> float:
        delay = float(conf.decimal(value))
        if not math.isfinite(delay) or delay <= 0:
            raise ValueError("expected a finite delay greater than zero")
        return delay

    return SessionRetryPolicy(settings.whole("registry_reads"),
                              settings.value("registry_delay_seconds", positive_delay))


@dataclass(frozen=True)
class RegistryRecordGone:
    """The file vanished, or its filename's process is proven gone."""


@dataclass(frozen=True)
class RegistryFileReadFailed:
    """An I/O error prevented reading the registry file."""

    reason: str


@dataclass(frozen=True)
class OtherSessionRecord:
    """The incomplete record identifies a different live session."""


@dataclass(frozen=True)
class ConfiguredRegistryDirectory:
    """Use the registry directory selected by the current environment."""


CONFIGURED_REGISTRY_DIRECTORY = ConfiguredRegistryDirectory()


def registry_unreadable_reason(paths: tuple[Path, ...]) -> str:
    return "session registry unreadable: " + ", ".join(map(str, paths))


class RegistryReadExpired(TimeoutError):
    """Keep the evidence from a registry scan that reaches its deadline."""

    def __init__(self, registry: RegistryRead) -> None:
        self.registry: RegistryRead = registry
        super().__init__(registry_unreadable_reason(registry.unreadable) if registry.unreadable
                         else "session registry read deadline passed")


def read_registry(*, directory: Path | ConfiguredRegistryDirectory = CONFIGURED_REGISTRY_DIRECTORY,
                  dependencies: Callable[[Path], None] | None = None,
                  for_session: str | None = None, deadline: float = math.inf, single_scan: bool = False,
                  process_deadline: float = math.inf) -> RegistryRead:
    """Report unreadable records unless their identity excludes the selected session."""
    if isinstance(directory, ConfiguredRegistryDirectory):
        directory = sessions_dir()
    if time.monotonic() >= deadline:
        raise RegistryReadExpired(RegistryRead((), ()))
    try:
        paths = [path for path in directory.iterdir() if path.suffix == ".json"]
    except OSError:
        return RegistryRead((), (directory,))
    policy = "single scan" if single_scan else retry_policy()
    return _read_paths(paths, policy, dependencies=dependencies, for_session=for_session, deadline=deadline,
                       process_deadline=process_deadline)


def _read_paths(paths: Iterable[Path], policy: SessionRetryPolicy | Literal["single scan"], *,
                dependencies: Callable[[Path], None] | None = None,
                for_session: str | None = None, deadline: float = math.inf,
                process_deadline: float = math.inf) -> RegistryRead:
    """Read every candidate before retrying incomplete records."""
    entries: list[RegistryObservation] = []
    pending = tuple(paths)
    unreadable: dict[Path, None] = {}
    scans = 1 if policy == "single scan" else policy.registry_reads
    process_deadline = min(deadline, process_deadline)
    for attempt in range(scans):
        for path in pending:
            if time.monotonic() >= deadline:
                raise RegistryReadExpired(RegistryRead(tuple(entries), tuple(unreadable)))
            observation = _read_observation(path, dependencies=dependencies, for_session=for_session,
                                            deadline=process_deadline)
            if isinstance(observation, (UnreadableSessionRecord, RegistryFileReadFailed)):
                unreadable[path] = None
            else:
                _ = unreadable.pop(path, None)
                if isinstance(observation, RegistryObservation):
                    entries.append(observation)
        if not unreadable or policy == "single scan" or attempt + 1 == scans:
            break
        if time.monotonic() + policy.registry_delay_seconds >= deadline:
            raise RegistryReadExpired(RegistryRead(tuple(entries), tuple(unreadable)))
        time.sleep(policy.registry_delay_seconds)
        pending = tuple(unreadable)
    result = RegistryRead(tuple(entries), tuple(unreadable))
    if time.monotonic() >= deadline:
        raise RegistryReadExpired(result)
    return result


def parse_session(parsed: object) -> RegistryEntry:
    """Validate one decoded registry write without reading its file again."""
    if not isinstance(parsed, dict):
        return UnreadableSessionRecord.FOUND
    data = cast(dict[str, object], parsed)
    pid = data.get("pid")
    session_id = data.get("sessionId")
    name = data.get("name")
    socket_path = data.get("messagingSocketPath")
    updated_at = data.get("updatedAt", data.get("startedAt"))
    proc_start = data.get("procStart")
    tmux = data.get("tmux")
    former = data.get("formerNames")
    entrypoint = data.get("entrypoint")
    cwd = data.get("cwd")
    status = data.get("status")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(session_id, str)
        or not isinstance(name, str)
        or not isinstance(socket_path, str)
        or not isinstance(updated_at, int)
        or isinstance(updated_at, bool)
    ):
        return UnreadableSessionRecord.FOUND
    return SessionRecord(
        pid=pid,
        sessionId=session_id,
        name=name,
        messagingSocketPath=socket_path,
        updatedAt=updated_at,
        procStart=proc_start if isinstance(proc_start, str) else "",
        tmux=tmux if isinstance(tmux, str) else "",
        formerNames=[name for name in cast(list[object], former) if isinstance(name, str)]
        if isinstance(former, list) else [],
        entrypoint=entrypoint if isinstance(entrypoint, str) else "",
        cwd=cwd if isinstance(cwd, str) else "",
        status=status if isinstance(status, str) else "",
    )


def process_start_before(pid: int, deadline: float) -> str | None:
    """Read a process start within the caller's deadline."""
    if time.monotonic() >= deadline:
        return None
    if deadline == math.inf or sys.platform != "darwin":
        return process_start(pid)
    observed = process_probe.process_start(pid, budget=process_probe.ProcessReadDeadline(deadline))
    return observed.start if isinstance(observed, (process_probe.Started, process_probe.Zombie)) else None


def _other_session(path: Path, raw: object, session_id: str, deadline: float) -> bool:
    """Prove a different conversation from the current process generation's record."""
    if not isinstance(raw, dict):
        return False
    record = cast(dict[str, object], raw)
    identity, pid, started = record.get("sessionId"), record.get("pid"), record.get("procStart")
    if (not isinstance(identity, str) or identity == session_id or not isinstance(pid, int)
            or isinstance(pid, bool) or pid <= 0 or path.name != f"{pid}.json"
            or not isinstance(started, str) or not started):
        return False
    return str(UUID(identity)) == identity and process_start_before(pid, deadline) == started


def _read_observation(path: Path, *, dependencies: Callable[[Path], None] | None = None,
                      for_session: str | None = None, deadline: float = math.inf,
                      ) -> RegistryObservation | UnreadableSessionRecord | RegistryRecordGone | RegistryFileReadFailed | OtherSessionRecord:
    """Read one record and check whether an incomplete record can belong to the session."""
    failure: UnreadableSessionRecord | RegistryFileReadFailed = UnreadableSessionRecord.FOUND
    try:
        if dependencies is not None:
            dependencies(path)
        raw = cast(object, json.loads(path.read_text()))
        record = parse_session(raw)
        if not isinstance(record, UnreadableSessionRecord):
            return RegistryObservation(record, cast(RegistryDetails, raw))
        if for_session is not None and _other_session(path, raw, for_session, deadline):
            return OtherSessionRecord()
    except FileNotFoundError:
        return RegistryRecordGone()
    except OSError as error:
        failure = RegistryFileReadFailed(str(error))
    except (ValueError, TypeError):
        pass
    if time.monotonic() < deadline and path.stem.isdigit() and _process_gone(int(path.stem)):
        return RegistryRecordGone()
    return failure


def _process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return True
    except OSError:
        pass  # A denied process probe does not prove absence.
    return False


def read_session(path: Path) -> RegistryEntry:
    reading = _read_paths((path,), retry_policy())
    return reading.entries[0].record if reading.entries else UnreadableSessionRecord.FOUND


def headless_process(pid: int, entrypoint: str = "") -> bool:
    """Exclude SDK and relay processes even before a session record exists."""
    return (entrypoint.startswith(HEADLESS_ENTRYPOINT_PREFIX)
            or isinstance(live_relay_identity(pid, relay_senders_directory()), RelayIdentity))


def headless(record: SessionRecord) -> bool:
    """A `claude -p` run, or a process identified by the relay launcher's PID record.

    It is no session: no roster lists it, and no name lookup finds it.
    """
    return headless_process(record["pid"], record.get("entrypoint", ""))


def running_session(record: SessionRecord, *, deadline: float = math.inf) -> bool:
    """The pid runs with its recorded start, or an older record has its socket. A headless run never counts."""
    if time.monotonic() >= deadline or headless(record):
        return False
    try:
        os.kill(record["pid"], 0)
    except PermissionError:
        pass
    except (ProcessLookupError, OverflowError):
        return False
    recorded_start = record.get("procStart", "")
    if recorded_start:
        return recorded_start == process_start_before(record["pid"], deadline)
    return messaging_socket_exists(record)


def messaging_socket_exists(record: SessionRecord) -> bool:
    try:
        return stat.S_ISSOCK(Path(record["messagingSocketPath"]).stat().st_mode)
    except (OSError, ValueError, TypeError):
        return False


def sessions_dir() -> Path:
    return sessions_directory()


@dataclass(frozen=True)
class UnverifiedSessionStart:
    """The session has no verified process start."""


@dataclass(frozen=True)
class LiveSessionProcess:
    """The registry or saved process identity positively identifies a live session."""

    pid: int
    # Keep equality by PID for callers that only use the live PID.
    started: str | UnverifiedSessionStart = field(default=UnverifiedSessionStart(), compare=False)


@dataclass(frozen=True)
class SessionNotLive:
    """The available registry or process identity establishes no live session."""


@dataclass(frozen=True)
class SessionLivenessUnknown:
    """Unreadable evidence prevents establishing whether the session is live."""

    reason: str
    unreadable_registry: tuple[Path, ...] = field(default=(), compare=False, repr=False)


def remote_control(record: SessionRecord) -> Literal["active", "absent"]:
    """Read only this confirmed session's Remote Control registry field."""
    try:
        value = cast(object, json.loads((sessions_dir() / f"{record['pid']}.json").read_text()))
        if isinstance(value, dict):
            bridge = cast(dict[str, object], value).get("bridgeSessionId")
            if isinstance(bridge, str) and bridge:
                return "active"
    except (OSError, ValueError, TypeError):
        pass
    return "absent"


def process_liveness(pid: int, recorded_start: str, *, deadline: float = math.inf
                     ) -> LiveSessionProcess | SessionNotLive | SessionLivenessUnknown:
    """Check the saved process identity without treating unreadable evidence as absence."""
    current = process_start_before(pid, deadline) if recorded_start else None
    deadline_reason = f"process identity read deadline passed for pid {pid}"
    if time.monotonic() >= deadline:
        return SessionLivenessUnknown(deadline_reason)
    if not recorded_start or (current is not None and current != recorded_start):
        return SessionNotLive()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        if time.monotonic() >= deadline:
            return SessionLivenessUnknown(deadline_reason)
        return SessionNotLive()
    except PermissionError:
        if current == recorded_start:
            return LiveSessionProcess(pid, recorded_start)
    except (OSError, OverflowError) as error:
        return SessionLivenessUnknown(f"process identity unreadable: {error}")
    if current is None:
        return SessionLivenessUnknown(f"process identity unreadable for pid {pid}")
    return LiveSessionProcess(pid, recorded_start)


@dataclass(frozen=True)
class SessionProcesses:
    """Every live registry record's pid for a session, from a complete registry read."""

    pids: tuple[int, ...]


def _session_observations(session_id: str, registry: RegistryRead, *, deadline: float = math.inf
                          ) -> Iterator[LiveSessionProcess | SessionLivenessUnknown]:
    for observation in registry.entries:
        registered = observation.record
        if registered["sessionId"] != session_id:
            continue
        running = running_session(registered) if deadline == math.inf else running_session(registered, deadline=deadline)
        if running:
            yield LiveSessionProcess(registered["pid"], registered.get("procStart") or UnverifiedSessionStart())
        else:
            observed = process_liveness(registered["pid"], registered.get("procStart", ""), deadline=deadline)
            if not isinstance(observed, SessionNotLive):
                yield observed
    if registry.unreadable:
        yield SessionLivenessUnknown(registry_unreadable_reason(registry.unreadable), registry.unreadable)


def _session_liveness(session_id: str, reading: RegistryRead, *, registry_deadline: float, process_deadline: float
                      ) -> LiveSessionProcess | SessionNotLive | SessionLivenessUnknown:
    """Use a live process to prove presence even when other records are unreadable."""
    result: SessionNotLive | SessionLivenessUnknown = SessionNotLive()
    for observed in _session_observations(session_id, reading, deadline=process_deadline):
        if isinstance(observed, LiveSessionProcess):
            return observed
        if isinstance(result, SessionNotLive):
            result = observed
    if isinstance(result, SessionNotLive) and time.monotonic() >= registry_deadline:
        return SessionLivenessUnknown("session registry read deadline passed")
    return result


def session_liveness(session_id: str, registry: RegistryRead | None = None, *, deadline: float = math.inf,
                     ) -> LiveSessionProcess | SessionNotLive | SessionLivenessUnknown:
    """Find a running session and its PID within the registry read deadline.

    Report unknown liveness when unreadable evidence or an expired deadline prevents a decision.
    An incomplete record that proves another conversation, such as one still starting, leaves the answer known.
    Pass one registry read to check multiple sessions."""
    deadline = worker_lifecycle.effective_deadline(deadline)
    reading = _liveness_registry.get() if registry is None else registry
    if isinstance(reading, ReadCurrentRegistry):
        try:
            reading = (read_registry(for_session=session_id) if deadline == math.inf
                       else read_registry(for_session=session_id, deadline=deadline))
        except RegistryReadExpired as error:
            reading = error.registry
    return _session_liveness(session_id, reading, registry_deadline=deadline, process_deadline=deadline)


def session_liveness_once(session_id: str, *, registry_deadline: float = math.inf, process_deadline: float = math.inf
                          ) -> LiveSessionProcess | SessionNotLive | SessionLivenessUnknown:
    """Scan the registry once and give its process checks a shared deadline."""
    process_deadline = min(registry_deadline, process_deadline)
    with process_identity.limit_process_reads(process_deadline):
        try:
            reading = read_registry(for_session=session_id, deadline=registry_deadline, single_scan=True,
                                    process_deadline=process_deadline)
        except RegistryReadExpired as error:
            reading = error.registry
        return _session_liveness(session_id, reading, registry_deadline=registry_deadline,
                                 process_deadline=process_deadline)


def session_liveness_at_process(session_id: str, process: LiveSessionProcess, *, deadline: float
                                ) -> LiveSessionProcess | SessionNotLive | SessionLivenessUnknown:
    """Check the registry file for the process that started the selected session."""
    pid = process.pid
    path = sessions_dir() / f"{pid}.json"
    process_deadline = deadline if deadline == math.inf else deadline + retry_policy().registry_delay_seconds
    elapsed = SessionLivenessUnknown(f"process identity read deadline passed for pid {pid}")
    with process_identity.limit_process_reads(process_deadline):
        observation = _read_observation(path, deadline=process_deadline)
        if isinstance(process.started, str):
            current = process_liveness(pid, process.started, deadline=process_deadline)
            if not isinstance(current, LiveSessionProcess):
                return current
        elif time.monotonic() < process_deadline and _process_gone(pid):
            return SessionNotLive()
        if isinstance(observation, RegistryRecordGone):
            return SessionLivenessUnknown(f"session registry file is missing: {path}")
        if isinstance(observation, RegistryFileReadFailed):
            return SessionLivenessUnknown(f"session registry read failed: {path}: {observation.reason}", (path,))
        if not isinstance(observation, RegistryObservation):
            return SessionLivenessUnknown(registry_unreadable_reason((path,)), (path,))
        record = observation.record
        if record["pid"] != pid:
            return SessionLivenessUnknown(f"session registry PID does not match pid {pid}: {path}")
        if record["sessionId"] != session_id:
            return SessionLivenessUnknown(f"session registry identifies another session: {path}")
        started = record.get("procStart") or UnverifiedSessionStart()
        if isinstance(process.started, str) and isinstance(started, str) and started != process.started:
            return SessionLivenessUnknown(f"session registry process start does not match pid {pid}: {path}")
        if time.monotonic() >= process_deadline:
            return elapsed
        running = (not headless(record) if isinstance(process.started, str) and started == process.started
                   else running_session(record, deadline=process_deadline))
        if time.monotonic() >= process_deadline:
            return elapsed
        if running:
            return LiveSessionProcess(pid, started)
        return SessionLivenessUnknown(f"session registry does not prove a live session for pid {pid}: {path}")


def session_processes(session_id: str) -> SessionProcesses | SessionLivenessUnknown:
    """Count all registered processes; incomplete evidence cannot prove a unique process."""
    pids: list[int] = []
    for observed in _session_observations(session_id, read_registry(for_session=session_id)):
        if isinstance(observed, SessionLivenessUnknown):
            return observed
        pids.append(observed.pid)
    return SessionProcesses(tuple(sorted(pids)))


def live_session(record: SessionRecord) -> bool:
    return running_session(record) and messaging_socket_exists(record)


def _matching_records(records: Iterable[SessionRecord], matches: Callable[[SessionRecord], bool]) -> list[SessionRecord]:
    return sorted((record for record in records if matches(record)),
                  key=lambda record: record["updatedAt"], reverse=True)


def running_records(registry: RegistryRead) -> list[SessionRecord]:
    """Every running record of one registry read, newest first, including processes without sockets."""
    return _matching_records((item.record for item in registry.entries), running_session)


@dataclass(frozen=True)
class RunningSessionEnumeration:
    """Keep the observed running sessions and the paths that prevent a complete read."""

    records: tuple[SessionRecord, ...]
    unreadable: tuple[Path, ...]


@dataclass(frozen=True)
class RunningSessionDiscoveryFailed:
    """An error prevented enumeration of running sessions."""

    reason: str


def enumerate_running_sessions(*, registry: RegistryRead | ReadCurrentRegistry = CURRENT_REGISTRY
                               ) -> RunningSessionEnumeration | RunningSessionDiscoveryFailed:
    try:
        if isinstance(registry, ReadCurrentRegistry):
            registry = read_registry()
        return RunningSessionEnumeration(tuple(running_records(registry)), registry.unreadable)
    except (OSError, ValueError) as error:
        return RunningSessionDiscoveryFailed(f"session registry discovery failed: {error}")


def running_sessions(*, registry: RegistryRead | ReadCurrentRegistry = CURRENT_REGISTRY) -> list[SessionRecord]:
    """Return observed running records, newest first."""
    return running_records(read_registry() if isinstance(registry, ReadCurrentRegistry) else registry)


def live_sessions() -> list[SessionRecord]:
    """Return observed running records with a messaging socket, newest first."""
    return _matching_records((item.record for item in read_registry().entries), live_session)


def _claude_project_roots() -> Iterator[Path]:
    return (directory / "projects" for directory in config_dirs())


def transcript_locations(session_id: str) -> list[Path]:
    """Return distinct transcript paths across the Claude accounts."""
    return sorted({path.resolve() for projects in _claude_project_roots()
                   for path in transcript_paths(projects, f"*/{session_id}.jsonl")})


def transcript_session_ids(wanted: Set[str]) -> set[str]:
    """Find Claude transcripts for the requested sessions with one scan per root."""
    if len(wanted) <= 1:
        return {identity for identity in wanted if transcript_locations(identity)}
    found: set[str] = set()
    scanned: set[Path] = set()
    for root in _claude_project_roots():
        try:
            projects = root.resolve()
        except (OSError, RuntimeError):
            # Python 3.12 raises RuntimeError for a symlink loop.
            continue
        if projects in scanned:
            continue
        scanned.add(projects)
        try:
            for path in projects.glob("*/*.jsonl*"):
                logical = uncompressed_path(path)
                if logical.suffix == ".jsonl" and logical.stem in wanted:
                    found.add(logical.stem)
        except OSError:
            continue
    return found


def latest_transcript(session_id: str, projects: Path) -> Path | None:
    """The session's transcript under the Claude projects folder: the newest one, when a resume left several."""
    transcripts = sorted(transcript_paths(projects, f"*/{session_id}.jsonl"), key=lambda path: path.stat().st_mtime)
    return transcripts[-1] if transcripts else None
