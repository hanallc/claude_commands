"""Read a process start without losing the reason for an absent identity."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager, nullcontext
import ctypes
from datetime import datetime, timezone
import errno
from functools import lru_cache
import os
import select
import signal
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING, NamedTuple, TypeVar, cast, final
from collections.abc import Generator
from urllib.parse import unquote

if TYPE_CHECKING:
    from typing import override
else:
    _Method = TypeVar("_Method")

    def override(method: _Method) -> _Method:
        return method


class Started:
    """A live process has this stored start identity."""

    def __init__(self, start: str) -> None:
        self.start: str = start

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Started and self.start == other.start


class Zombie:
    """An ended process still owns its PID and start identity."""

    def __init__(self, start: str) -> None:
        self.start: str = start

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Zombie and self.start == other.start


class Gone:
    """The process no longer exists."""

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Gone


class Unreadable:
    """The process can exist, but its start cannot be read."""

    def __init__(self, reason: str) -> None:
        self.reason: str = reason

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Unreadable and self.reason == other.reason


if TYPE_CHECKING:
    ProcessStart = Started | Zombie | Gone | Unreadable
else:
    # Python 3.9 imports this module from board.sh. Annotations stay deferred.
    ProcessStart = object


def process_start_format() -> str:
    """Name the identity format used on this host."""
    return "darwin-lstart-utc-c-v1" if sys.platform == "darwin" else "linux-proc-stat22-v1"


def process_start(pid: int) -> ProcessStart:
    """Read the process start from the host."""
    return (darwin_process_start(pid) if sys.platform == "darwin"
            else proc_table_start(pid, Path(os.environ.get("VERIFY_PROC_ROOT", "/proc"))))


def darwin_process_start(pid: int) -> ProcessStart:
    if pid <= 0:
        return Unreadable("invalid process id")
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart=", "-o", "stat="],
            capture_output=True, text=True, timeout=5, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        return Unreadable(str(error))
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return Gone()
    if result.returncode:
        return Unreadable(result.stderr.strip() or "ps failed")
    fields = result.stdout.strip().rsplit(None, 1)
    if (len(fields) != 2 or not re.fullmatch(
            r"[A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", fields[0])
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+<>-]*", fields[1])):
        return Unreadable("invalid ps process identity")
    return Zombie(fields[0]) if fields[1].startswith("Z") else Started(fields[0])


def proc_table_start(pid: int, proc_root: Path) -> ProcessStart:
    """Read the process start from the specified Linux process table."""
    if pid <= 0:
        return Unreadable("invalid process id")
    try:
        path = proc_root / str(pid) / "stat"
        _, separator, rest = path.read_bytes().rpartition(b")")
        fields = rest.split()
        if not separator or len(fields) <= 19 or not fields[19].isdigit() or fields[0] not in (b"R", b"S", b"D", b"Z", b"T", b"t", b"X", b"x", b"K", b"W", b"P", b"I"):
            return Unreadable("invalid process stat fields")
        start = fields[19].decode("ascii")
        return Zombie(start) if fields[0] in (b"Z", b"X") else Started(start)
    except (FileNotFoundError, ProcessLookupError):
        return Gone()
    except (OSError, UnicodeError) as error:
        return Unreadable(str(error))


class DarwinProcessRow(NamedTuple):
    pid: int
    parent: int
    group: int
    uid: int
    state: str
    rss_kib: int
    start: str


def darwin_process_rows() -> list[DarwinProcessRow]:
    """Read the Mac process table with one ps command."""
    result = subprocess.run(
        ["/bin/ps", "-ax", "-o", "pid=", "-o", "ppid=", "-o", "pgid=",
         "-o", "uid=", "-o", "stat=", "-o", "rss=", "-o", "lstart="],
        capture_output=True, text=True, timeout=5, check=True,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    rows: list[DarwinProcessRow] = []
    for row in result.stdout.splitlines():
        pid, parent, group, uid, state, rss, *start = row.split(None, 6)
        if not start and not state.startswith("Z"):
            raise ValueError(f"missing start time for process {pid}")
        rows.append(DarwinProcessRow(int(pid), int(parent), int(group), int(uid), state, int(rss), start[0] if start else ""))
    return rows


def host_process_start(pid: int) -> ProcessStart:
    """Read a real process without a fixture process table override."""
    return process_start(pid) if sys.platform == "darwin" else proc_table_start(pid, Path("/proc"))


def process_gone(pid: int) -> bool:
    """Check whether the system removed the PID."""
    reading = host_process_start(pid)
    if isinstance(reading, Unreadable):
        raise OSError(f"cannot read process {pid}: {reading.reason}")
    return isinstance(reading, Gone)


@contextmanager
def process_exit_descriptor(pid: int) -> Generator[int]:
    """Own a descriptor that becomes readable when the process exits."""
    backend = darwin_exit_descriptor if sys.platform == "darwin" else linux_exit_descriptor
    with backend(pid) as descriptor:
        yield descriptor


@contextmanager
def darwin_exit_descriptor(pid: int) -> Generator[int]:
    with (closing(select.kqueue()) if sys.platform == "darwin" else nullcontext()) as queue:
        _ = (queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC,
                            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)], 0, 0)
             if sys.platform == "darwin" else unavailable_exit_descriptor(pid))
        yield queue.fileno() if sys.platform == "darwin" else unavailable_exit_descriptor(pid)


def unavailable_exit_descriptor(pid: int) -> int:
    raise OSError(f"kqueue process watches require macOS: {pid}")


@contextmanager
def linux_exit_descriptor(pid: int) -> Generator[int]:
    descriptor = os.pidfd_open(pid) if sys.platform == "linux" else -1
    if descriptor < 0:
        raise OSError(f"pidfd process watches require Linux: {pid}")
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def wait_for_process_exit(pids: set[int], timeout: float) -> bool:
    """Wait for any of the processes to exit without collecting its status."""
    with ExitStack() as watches:
        readiness = select.poll()
        for pid in pids:
            try:
                descriptor = watches.enter_context(process_exit_descriptor(pid))
            except ProcessLookupError:
                return True
            readiness.register(descriptor, select.POLLIN)
        events = readiness.poll(max(0.0, timeout) * 1000) if pids else []
        if any(event & (select.POLLERR | select.POLLNVAL) for _, event in events):
            raise OSError("cannot read a process exit descriptor")
        return bool(events)


class ChildStillRunning:
    """The child has no exit status yet."""


def observe_child_exit(pid: int, *, block: bool = True) -> int | ChildStillRunning:
    """Read the exit code without reaping the child."""
    if sys.platform not in ("darwin", "linux"):
        raise OSError("waiting without reaping requires macOS or Linux")
    flags = os.WEXITED | os.WNOWAIT
    if not block:
        flags |= os.WNOHANG
    result = os.waitid(os.P_PID, pid, flags)
    if result is None or result.si_pid == 0:
        return ChildStillRunning()
    if result.si_pid != pid:
        raise OSError(f"received a wait result for process {result.si_pid} while waiting for child {pid}")
    if result.si_code == os.CLD_EXITED:
        return result.si_status & 0xff
    if result.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
        return -result.si_status
    raise OSError(f"unexpected termination kind {result.si_code} for child {pid}")


def wait_for_child_exit(pid: int, *, block: bool = True) -> bool:
    """Observe a child's exit while the parent retains its wait status."""
    return isinstance(observe_child_exit(pid, block=block), int)


def stop_linux_adopted_processes(variable: str, owner: str, timeout: float, *, leader: int,
                                 preserve_leader: bool = False) -> None:
    """Stop and reap the marked children that the gate adopted."""
    prefix = (variable + "=").encode()
    token = owner.encode()
    deadline = time.monotonic() + timeout
    groups = {leader}
    sessions = {leader}
    while True:
        watched: dict[int, int] = {}
        denied: dict[int, tuple[int, int, PermissionError]] = {}
        with ExitStack() as descriptors:
            children: set[int] = set()
            for path in Path("/proc/self/task").glob("*/children"):
                try:
                    children.update(map(int, path.read_bytes().split()))
                except FileNotFoundError:
                    continue
            readiness = select.poll()
            for pid in sorted(children):
                try:
                    descriptor = descriptors.enter_context(linux_exit_descriptor(pid))
                    group, session = os.getpgid(pid), os.getsid(pid)
                    try:
                        environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                    except PermissionError as error:
                        denied[pid] = (group, session, error)
                        continue
                    if any(value.startswith(prefix) and token in value[len(prefix):].split(b":")
                           for value in environment):
                        groups.add(group)
                        sessions.add(session)
                        kill_linux_process_descriptor(descriptor)
                        readiness.register(descriptor, select.POLLIN)
                        watched[descriptor] = pid
                except (FileNotFoundError, ProcessLookupError):
                    continue
            if not watched:
                for pid, (group, session, error) in denied.items():
                    if (group in groups or session in sessions) and not isinstance(host_process_start(pid), (Gone, Zombie)):
                        raise PermissionError(error.errno, f"cannot read the environment of adopted process {pid}") from error
                return
            while watched:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"adopted processes did not stop: {list(watched.values())}")
                for descriptor, events in readiness.poll(remaining * 1000):
                    if events & (select.POLLERR | select.POLLNVAL):
                        raise OSError("cannot read an adopted process exit descriptor")
                    pid = watched.pop(descriptor)
                    readiness.unregister(descriptor)
                    if preserve_leader and pid == leader:
                        # The Gate collects the leader's status and CPU usage with wait4.
                        continue
                    try:
                        _ = os.waitpid(pid, 0)
                    except ChildProcessError:
                        pass


def kill_linux_process_descriptor(descriptor: int) -> None:
    _ = (signal.pidfd_send_signal(descriptor, signal.SIGKILL)
         if sys.platform == "linux" else unavailable_exit_descriptor(descriptor))


class NoProcessStartCutoff:
    """There is no valid cutoff that permits stopping a process."""


class ProcessStartCutoff(NamedTuple):
    boot_ticks: int
    wall_second: int = 0

    def includes(self, start: str) -> bool:
        """Check whether the process started strictly before the cutoff."""
        if start.isdecimal():
            return int(start) < self.boot_ticks
        if not self.wall_second:
            return False
        started = datetime.strptime(start, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        return started.timestamp() < self.wall_second


def capture_process_start_cutoff() -> ProcessStartCutoff:
    """Read the cutoff in the units that the process table uses."""
    clock = time.CLOCK_BOOTTIME if sys.platform == "linux" else time.CLOCK_MONOTONIC_RAW
    boot_ticks = time.clock_gettime_ns(clock) * os.sysconf("SC_CLK_TCK") // 1_000_000_000
    # Darwin ps reports UTC wall time with one-second precision.
    wall_second = time.time_ns() // 1_000_000_000 if sys.platform == "darwin" else 0
    return ProcessStartCutoff(boot_ticks, wall_second)


def fixture_stat_start(value: str) -> str:
    """Decode a native Mac start time stored in a private stat field."""
    return (unquote(value.removeprefix("darwin:"))
            if sys.platform == "darwin" and value.startswith("darwin:") else value)


@lru_cache(maxsize=1)
def darwin_argument_capacity() -> int:
    library = ctypes.CDLL(None, use_errno=True)
    capacity = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(capacity))
    if library.sysctlbyname(b"kern.argmax", ctypes.byref(capacity), ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "cannot read the process argument capacity")
    return capacity.value


def darwin_process_arguments(pid: int) -> tuple[list[bytes], list[bytes]]:
    """Read the initial arguments and environment of a Mac process."""
    library = ctypes.CDLL(None, use_errno=True)
    buffer = ctypes.create_string_buffer(darwin_argument_capacity())
    size = ctypes.c_size_t(len(buffer))
    # CTL_KERN and KERN_PROCARGS2 select the process argument block.
    selector = (ctypes.c_int * 3)(1, 49, pid)
    if library.sysctl(selector, len(selector), buffer, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"cannot read the arguments of process {pid}")
    header = ctypes.sizeof(ctypes.c_int)
    data = buffer.raw[:size.value]
    argc = int.from_bytes(data[:header], sys.byteorder, signed=True)
    _, separator, payload = data[header:].partition(b"\0")
    if not separator or argc < 1:
        raise ValueError(f"invalid argument block for process {pid}")
    words = payload.lstrip(b"\0").split(b"\0")
    if len(words) <= argc:
        raise ValueError(f"truncated argument block for process {pid}")
    return words[:argc], [word for word in words[argc:] if word]


class DarwinProcessIdentity(NamedTuple):
    pid: int
    unique_id: int
    parent_unique_id: int
    version: int


@final
class DarwinProcessIdentityInfo(ctypes.Structure):
    """Match the Darwin proc_uniqidentifierinfo structure."""

    _fields_ = [("uuid", ctypes.c_ubyte * 16), ("unique_id", ctypes.c_uint64),
                ("parent_unique_id", ctypes.c_uint64), ("version", ctypes.c_int32),
                ("parent_version", ctypes.c_int32), ("reserved", ctypes.c_uint64 * 2)]


@lru_cache(maxsize=1)
def darwin_libproc() -> ctypes.CDLL:
    return ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)


def darwin_process_identity(pid: int) -> DarwinProcessIdentity:
    """Read an identity that the kernel checks when it sends a signal."""
    info = DarwinProcessIdentityInfo()
    # PROC_PIDUNIQIDENTIFIERINFO selects the unique id and audit token version.
    _ = ctypes.set_errno(0)
    size = cast(int, darwin_libproc().proc_pidinfo(pid, 17, 1, ctypes.byref(info), ctypes.sizeof(info)))
    if size != ctypes.sizeof(info):
        raise OSError(ctypes.get_errno() or errno.ESRCH, f"cannot read identity of process {pid}")
    return DarwinProcessIdentity(pid, cast(int, info.unique_id), cast(int, info.parent_unique_id),
                                 cast(int, info.version))


def darwin_signal_process(identity: DarwinProcessIdentity, signum: int) -> None:
    """Signal the recorded process. Refuse a reused PID or a different exec."""
    token = (ctypes.c_uint32 * 8)()
    token[5], token[7] = identity.pid, identity.version
    error = cast(int, darwin_libproc().proc_signal_with_audittoken(ctypes.byref(token), signum))
    if error:
        raise OSError(error, f"cannot signal process {identity.pid}")


class NoDarwinJobLeader(NamedTuple):
    """The job can have descendants, but its leader identity is missing."""

    first_unique_id: int = 0


NO_DARWIN_JOB_LEADER = NoDarwinJobLeader()


class DarwinSnapshotLinks(NamedTuple):
    children: dict[int, set[int]]
    groups: dict[int, int]
    sessions: dict[int, int]
    direct: set[int]


class DarwinCleanupRefresh(NamedTuple):
    identities: dict[int, DarwinProcessIdentity]
    unresolved: set[int]


class NoDarwinCleanupRefresh:
    """The last scan left no live process with unresolved ownership."""


@final
class DarwinJobWitnesses:
    """Keep verified ownership and links between cleanup scans."""

    def __init__(self, leader: DarwinProcessIdentity | NoDarwinJobLeader) -> None:
        self.leader = leader
        self.first_unique_id = leader.unique_id if isinstance(leader, DarwinProcessIdentity) else leader.first_unique_id
        self.owned: set[int] = set()
        self.groups: set[int] = set()
        self.sessions: set[int] = set()
        self.anchor_identities: dict[int, int] = {}
        if isinstance(leader, DarwinProcessIdentity):
            self.owned.add(leader.unique_id)
            self.groups.add(leader.pid)
            self.sessions.add(leader.pid)
            self.anchor_identities[leader.pid] = leader.unique_id
        self.reused_anchors: set[int] = set()
        self.previous_candidates: set[int] = set()
        self.refresh: DarwinCleanupRefresh | NoDarwinCleanupRefresh = NoDarwinCleanupRefresh()

    def observe(self, identity: DarwinProcessIdentity) -> None:
        expected = self.anchor_identities.get(identity.pid)
        if expected is not None and identity.unique_id != expected:
            self.reused_anchors.add(identity.pid)
            self.groups.discard(identity.pid)
            self.sessions.discard(identity.pid)

    def remember(self, position: DarwinJobPosition) -> None:
        pid = position.identity.pid
        self.groups.add(position.group)
        self.sessions.add(position.session)
        if pid in (position.group, position.session):
            self.anchor_identities[pid] = position.identity.unique_id
            self.reused_anchors.discard(pid)


class DarwinJobPosition(NamedTuple):
    identity: DarwinProcessIdentity
    group: int
    session: int


class DarwinJobMembers(NamedTuple):
    owned: tuple[DarwinProcessIdentity, ...]
    unreadable: tuple[int, ...]
    deferred: bool
    clean: bool


class DarwinCleanupUnreadable(OSError):
    """Cleanup cannot verify ownership of a live process linked to the job."""


def darwin_record_ancestry(identities: dict[int, DarwinProcessIdentity], owned: set[int]) -> None:
    while children := {identity.unique_id for identity in identities.values()
                       if identity.parent_unique_id in owned and identity.unique_id not in owned}:
        owned.update(children)


def darwin_linked_pids(links: DarwinSnapshotLinks, witnesses: DarwinJobWitnesses,
                      retained: set[int]) -> set[int]:
    """Follow snapshot links that can require a refusal."""
    blocked = witnesses.reused_anchors - links.direct
    groups = witnesses.groups - witnesses.reused_anchors
    sessions = witnesses.sessions - witnesses.reused_anchors
    linked = set(witnesses.anchor_identities) | links.direct | retained
    linked.update(pid for pid, group in links.groups.items() if group in groups)
    linked.update(pid for pid, session in links.sessions.items() if session in sessions)
    linked.difference_update(blocked)
    frontier = set(linked)
    while frontier:
        children = {child for pid in frontier for child in links.children.get(pid, ())}
        frontier = children - linked - blocked
        linked.update(frontier)
    return linked


def darwin_session_cutoff() -> int:
    """Read the unique ID of a child that this scan starts."""
    try:
        with subprocess.Popen(["/bin/sh", "-c", "exit 0"]) as child:
            return darwin_process_identity(child.pid).unique_id
    except OSError as error:
        raise DarwinCleanupUnreadable(f"cannot acquire the Darwin scan cutoff: {error}") from error


def darwin_matching_leader(leader: DarwinProcessIdentity, witnesses: DarwinJobWitnesses) -> bool:
    try:
        current = darwin_process_identity(leader.pid)
    except OSError:
        return False
    witnesses.observe(current)
    return current.unique_id == leader.unique_id


def darwin_marked_processes(variable: str, owner: str, witnesses: DarwinJobWitnesses) -> DarwinJobMembers:
    """Find job members and retain links to processes that change during the scan."""
    prefix = (variable + "=").encode()
    token = owner.encode()
    rows = {row.pid: row for row in darwin_process_rows()}
    children: dict[int, set[int]] = {}
    for row in rows.values():
        children.setdefault(row.parent, set()).add(row.pid)

    uid, self_pid = os.getuid(), os.getpid()
    running = {pid for pid, row in rows.items() if pid != self_pid and not row.state.startswith("Z")}
    eligible = {pid for pid in running if rows[pid].uid == uid}
    leader = witnesses.leader
    pinned_leader = 0
    if isinstance(leader, DarwinProcessIdentity):
        row = rows.get(leader.pid)
        if row is not None and row.state.startswith("Z") and darwin_matching_leader(leader, witnesses):
            pinned_leader = leader.pid
    cutoff = darwin_session_cutoff() if eligible else 0
    identities: dict[int, DarwinProcessIdentity] = {}
    positions: dict[int, DarwinJobPosition] = {}
    sessions: dict[int, int] = {}
    for pid in sorted(eligible | (witnesses.anchor_identities.keys() & rows.keys())):
        try:
            first = darwin_process_identity(pid)
            witnesses.observe(first)
            if pid not in eligible:
                continue
            if first.unique_id < witnesses.first_unique_id:
                eligible.remove(pid)
                continue
            identities[pid] = first
            group, session = os.getpgid(pid), os.getsid(pid)
            sessions[pid] = session
            current = darwin_process_identity(pid)
            witnesses.observe(current)
            if current.unique_id == first.unique_id:
                positions[pid] = DarwinJobPosition(current, group, session)
        except OSError:
            if pid in eligible and pid not in sessions:
                sessions[pid] = darwin_session(pid)

    darwin_record_ancestry(identities, witnesses.owned)
    marked: set[int] = set()
    for pid, position in tuple(positions.items()):
        if position.identity.unique_id in witnesses.owned:
            continue
        try:
            _, environment = darwin_process_arguments(pid)
        except (OSError, ValueError):
            continue
        if not any(value.startswith(prefix) and token in value[len(prefix):].split(b":") for value in environment):
            continue
        marked.add(pid)
        try:
            confirmed = darwin_process_identity(pid)
            witnesses.observe(confirmed)
        except OSError:
            del positions[pid]
            continue
        if confirmed.unique_id != position.identity.unique_id:
            del positions[pid]
            continue
        positions[pid] = DarwinJobPosition(confirmed, position.group, position.session)
        witnesses.owned.add(confirmed.unique_id)

    darwin_record_ancestry(identities, witnesses.owned)
    if pinned_leader and isinstance(leader, DarwinProcessIdentity) and not darwin_matching_leader(leader, witnesses):
        pinned_leader = 0

    # Age can establish session continuity. A process can change its group at any time.
    owned_sessions = {position.session for position in positions.values()
                      if position.identity.unique_id in witnesses.owned}
    trusted_sessions = {position.session for position in positions.values()
                        if position.identity.unique_id in witnesses.owned and position.identity.unique_id < cutoff}
    deferred: set[int] = set()
    for pid, position in positions.items():
        unique_id = position.identity.unique_id
        if unique_id in witnesses.owned:
            continue
        if (pinned_leader and position.session == pinned_leader
                or position.session in trusted_sessions and unique_id < cutoff):
            witnesses.owned.add(unique_id)
        elif position.session in owned_sessions:
            deferred.add(pid)
    darwin_record_ancestry(identities, witnesses.owned)
    members = {pid: position.identity for pid, position in positions.items()
               if position.identity.unique_id in witnesses.owned}
    for pid in members:
        witnesses.remember(positions[pid])

    # A prior snapshot can preserve a link after the process changes its parent.
    direct = marked | {pid for pid, first in identities.items() if first.unique_id in witnesses.owned}
    links = DarwinSnapshotLinks(children, {pid: rows[pid].group for pid in eligible}, sessions, direct)
    retained: set[int] = set()
    if isinstance(witnesses.refresh, DarwinCleanupRefresh):
        prior, unresolved = witnesses.refresh
        retained = set(unresolved)
        for pid in retained & prior.keys() & identities.keys():
            if prior[pid].unique_id != identities[pid].unique_id:
                retained.remove(pid)

    candidates = (darwin_linked_pids(links, witnesses, retained) & eligible) | (retained & running) | deferred
    unresolved = {pid for pid in candidates - members.keys()
                  if not isinstance(darwin_process_start(pid), (Gone, Zombie))}
    unreadable = tuple(sorted(unresolved - deferred))
    clean = not candidates and not witnesses.previous_candidates
    witnesses.previous_candidates = candidates
    witnesses.refresh = DarwinCleanupRefresh(identities, unresolved) if unresolved else NoDarwinCleanupRefresh()
    return DarwinJobMembers(tuple(members.values()), unreadable, bool(deferred & unresolved), clean)


def darwin_session(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return 0


def stop_darwin_marked_processes(variable: str, owner: str, timeout: float, *,
                                leader: DarwinProcessIdentity | NoDarwinJobLeader = NO_DARWIN_JOB_LEADER) -> None:
    """Stop job members and fail if their ownership cannot be verified."""
    deadline = time.monotonic() + timeout
    witnesses = DarwinJobWitnesses(leader)
    clean_scans = 0
    while True:
        refreshing = isinstance(witnesses.refresh, DarwinCleanupRefresh)
        members, unreadable, deferred, clean = darwin_marked_processes(variable, owner, witnesses)
        clean_scans = clean_scans + 1 if clean else 0
        if unreadable:
            if refreshing:
                raise DarwinCleanupUnreadable(f"cannot read ownership of live processes {list(unreadable)}")
            continue
        if clean_scans == 2:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"marked processes did not stop: {[member.pid for member in members]}")
        if deferred:
            continue
        for member in members:
            try:
                darwin_signal_process(member, signal.SIGKILL)
            except ProcessLookupError:
                # An exec can change the audit token. The next scan reads its new identity.
                continue


@lru_cache(maxsize=1)
def darwin_boot_identity() -> str:
    from scripts.lib.boot_identity import parse_boot_id

    return parse_boot_id(subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True, timeout=2))


def darwin_memory_footprint_kib(pid: int) -> int:
    """Read the task footprint, including pages charged to the compressor."""
    # RUSAGE_INFO_V0 has a 16-byte UUID followed by ten uint64 fields.
    usage = (ctypes.c_uint64 * 12)()
    if darwin_libproc().proc_pid_rusage(pid, 0, ctypes.byref(usage)):
        raise OSError(ctypes.get_errno() or errno.ESRCH, f"cannot read footprint of process {pid}")
    return cast(int, usage[9]) // 1024


def darwin_sysctl_integer(name: str) -> int:
    """Read a native integer sysctl value."""
    libc = ctypes.CDLL(None, use_errno=True)
    data = ctypes.create_string_buffer(8)
    size = ctypes.c_size_t(len(data))
    if libc.sysctlbyname(name.encode("ascii"), data, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"cannot read {name}")
    if size.value not in (4, 8):
        raise ValueError(f"unexpected integer size for {name}")
    return int.from_bytes(data.raw[:size.value], sys.byteorder)
