"""One wall-clock escape hatch for test synchronization, separate from lifecycle time."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from concurrent.futures import Future
from dataclasses import dataclass, field
import functools
import os
from pathlib import Path
import signal
import socket
import sys
import threading
from time import monotonic
from types import FrameType


# A real hang must fail well before the gate's 1800-second module limit.
# Lifecycle deadlines use the test clock; this is only a wall-clock escape hatch.
TEST_HANG_GUARD_SECS = 600
PROC_ROOT = Path("/proc")


@dataclass(frozen=True)
class ProcessStat:
    pid: int
    parent: int
    group: int
    started_ticks: int
    state: str
    cpu_ticks: int
    name: str

    def same_owner(self, other: ProcessStat) -> bool:
        return (self.pid, self.parent, self.group, self.started_ticks) == (
            other.pid, other.parent, other.group, other.started_ticks)


@dataclass(frozen=True)
class ProcessRow:
    process: ProcessStat
    age_seconds: float
    cpu_seconds: float
    write_calls: str
    command: str

    def line(self) -> str:
        process = self.process
        return (f"{process.pid} {process.parent} {process.group} {process.state} {self.age_seconds:.0f} "
                f"{self.cpu_seconds:.2f} {self.write_calls} {self.command[:300]}")


def _read_process_stat(entry: Path) -> ProcessStat:
    raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
    start, end = raw.index("("), raw.rindex(")")
    fields = raw[end + 2:].split()
    return ProcessStat(pid=int(raw[:start]), parent=int(fields[1]), group=int(fields[2]),
                       started_ticks=int(fields[19]), state=fields[0],
                       cpu_ticks=int(fields[11]) + int(fields[12]), name=raw[start + 1:end])


def _process_stats(proc: Path) -> dict[int, ProcessStat]:
    processes: dict[int, ProcessStat] = {}
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            process = _read_process_stat(entry)
        except (OSError, ValueError, IndexError):
            continue
        processes[process.pid] = process
    return processes


@contextmanager
def _open_process(entry: Path, owner: ProcessStat) -> Generator[Path]:
    """Pin the process directory so PID reuse cannot redirect the reads."""
    descriptor = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        pinned = Path("/proc/self/fd") / str(descriptor)
        if not owner.same_owner(_read_process_stat(pinned)):
            raise ProcessLookupError
        yield pinned
        if not owner.same_owner(_read_process_stat(pinned)):
            raise ProcessLookupError
    finally:
        os.close(descriptor)


def _pipe_descriptors(entry: Path) -> Generator[tuple[Path, str]]:
    try:
        for descriptor in (entry / "fd").iterdir():
            try:
                pipe = os.readlink(descriptor)
            except OSError:
                continue
            if pipe.startswith("pipe:["):
                yield descriptor, pipe
    except OSError:
        return


def _pipe_has_access(descriptor: Path, pipe: str, *access_modes: int) -> bool:
    try:
        info = (descriptor.parent.parent / "fdinfo" / descriptor.name).read_text(encoding="ascii")
        for line in info.splitlines():
            key, _, value = line.partition(":")
            if key == "flags":
                return (int(value, 8) & os.O_ACCMODE in access_modes and os.readlink(descriptor) == pipe)
    except (OSError, ValueError):
        pass
    return False


def _read_end_pipes(proc: Path, tree: dict[int, int], processes: dict[int, ProcessStat]) -> set[str]:
    pipes: set[str] = set()
    for pid in tree:
        try:
            with _open_process(proc / str(pid), processes[pid]) as entry:
                read_ends = {pipe for fd, pipe in _pipe_descriptors(entry) if _pipe_has_access(fd, pipe, os.O_RDONLY)}
        except (OSError, ValueError, IndexError):
            continue
        pipes.update(read_ends)
    return pipes


def _keeps_pipe_open(entry: Path, owner: ProcessStat, read_ends: set[str]) -> bool:
    try:
        with _open_process(entry, owner) as pinned:
            return any(pipe in read_ends and _pipe_has_access(fd, pipe, os.O_WRONLY, os.O_RDWR)
                       for fd, pipe in _pipe_descriptors(pinned))
    except (OSError, ValueError, IndexError):
        return False


def _process_row(proc: Path, owner: ProcessStat, uptime: float, ticks: int) -> ProcessRow:
    with _open_process(proc / str(owner.pid), owner) as entry:
        command = (entry / "cmdline").read_bytes()
        try:
            io = (entry / "io").read_text(encoding="ascii")
            writes = next((line.split()[1] for line in io.splitlines() if line.startswith("syscw:")), "-")
        except OSError:
            writes = "-"
    text = command.replace(b"\0", b" ").decode(errors="replace").strip()
    return ProcessRow(owner, uptime - owner.started_ticks / ticks, owner.cpu_ticks / ticks, writes, text or owner.name)


def _tree_depths(processes: dict[int, ProcessStat], root: int) -> dict[int, int]:
    children: dict[int, list[int]] = {}
    for process in processes.values():
        children.setdefault(process.parent, []).append(process.pid)
    tree: dict[int, int] = {}
    pending = [(root, 0)]
    while pending:
        pid, depth = pending.pop()
        if pid not in processes or pid in tree:
            continue
        tree[pid] = depth
        pending.extend((child, depth + 1) for child in sorted(children.get(pid, []), reverse=True))
    return tree


def write_process_tree(name: str) -> None:
    """Write process details for the test tree and its groups before a hang fails the test."""
    proc = PROC_ROOT
    if not (proc / "uptime").is_file():
        print(f"{name}: no /proc on this machine, so no process tree", file=sys.stderr, flush=True)
        return
    ticks = os.sysconf("SC_CLK_TCK")
    uptime = float((proc / "uptime").read_text(encoding="ascii").split()[0])
    processes = _process_stats(proc)
    tree = _tree_depths(processes, os.getpid())
    # The test process shares its group with the runner, so only the groups of its descendants count.
    test_group = os.getpgrp()
    groups = {processes[pid].group for pid in tree} - {test_group}
    read_ends = _read_end_pipes(proc, tree, processes)
    if read_ends:
        # A reparented process can keep a test pipe open after its whole group leaves the tree.
        for pid, owner in processes.items():
            if (pid not in tree and owner.group != test_group and owner.group not in groups
                    and _keeps_pipe_open(proc / str(pid), owner, read_ends)):
                groups.add(owner.group)
    lines = [f"{name}: process tree before the hang fails the test (pid parent pgid state age_s cpu_s syscw command)"]
    outside: list[str] = []
    for pid in (*tree, *sorted(pid for pid, owner in processes.items() if pid not in tree and owner.group in groups)):
        try:
            row = _process_row(proc, processes[pid], uptime, ticks)
        except (OSError, ValueError, IndexError):
            continue
        if pid in tree:
            lines.append(f"{'  ' * tree[pid]}{row.line()}")
        else:
            outside.append(row.line())
    if outside:
        lines.append(f"{name}: processes outside the tree in a group of the tree")
        lines.extend(outside)
    print("\n".join(lines), file=sys.stderr, flush=True)


class FixtureHang(BaseException):
    """Escape product recovery handlers when synchronous fixture work hangs."""


@dataclass
class LauncherHangGuard:
    """Bound a launcher handshake without letting machine load advance test time."""

    name: str
    started: float = field(default_factory=monotonic)

    def remaining(self) -> float:
        remaining = TEST_HANG_GUARD_SECS - (monotonic() - self.started)
        if remaining <= 0:
            raise TimeoutError(f"{self.name}: launcher hang guard expired")
        return remaining

    def event(self, event: threading.Event) -> None:
        if not event.wait(timeout=self.remaining()):
            raise TimeoutError(f"{self.name}: launcher event never arrived")

    def result[T](self, future: Future[T]) -> T:
        try:
            return future.result(timeout=self.remaining())
        except TimeoutError as error:
            if future.done():
                raise
            raise TimeoutError(f"{self.name}: future never completed") from error

    def join(self, thread: threading.Thread) -> None:
        thread.join(timeout=self.remaining())
        if thread.is_alive():
            raise TimeoutError(f"{self.name}: thread never stopped")

    @contextmanager
    def protect(self) -> Generator[None]:
        """Interrupt a main-thread fixture blocked inside synchronous I/O or a lock."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("synchronous hang protection requires the main test thread")

        def expired(_signum: int, _frame: FrameType | None) -> None:
            # Product recovery also catches Exception. The one-shot alarm must
            # escape that boundary so recovery cannot silently consume it.
            site = (f" at {_frame.f_code.co_filename}:{_frame.f_lineno} ({_frame.f_code.co_name})"
                    if _frame is not None else "")
            try:
                write_process_tree(self.name)
            finally:
                raise FixtureHang(f"{self.name}: synchronous fixture hang guard expired{site}") from None

        handler = signal.signal(signal.SIGALRM, expired)
        previous = signal.setitimer(signal.ITIMER_REAL, self.remaining())
        try:
            yield
        finally:
            _ = signal.setitimer(signal.ITIMER_REAL, *previous)
            _ = signal.signal(signal.SIGALRM, handler)

    def callback[**P, T](self, callback: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(callback)
        def bounded(*args: P.args, **kwargs: P.kwargs) -> T:
            _ = self.remaining()
            return callback(*args, **kwargs)

        return bounded

    def change[T](self, wait: Callable[[socket.socket, float], T],
                  lifecycle_now: Callable[[], float]) -> T:
        """Wake a frozen-clock file wait on a real hang, without expiring its deadline."""
        expired = threading.Event()
        wake, peer = socket.socketpair()
        with wake, peer:
            def interrupt() -> None:
                expired.set()
                try:
                    peer.sendall(b"hang")
                except OSError:
                    pass  # The state event won the race and the wait already closed.

            timer = threading.Timer(self.remaining(), interrupt)
            timer.daemon = True
            timer.start()
            try:
                outcome = wait(wake, lifecycle_now() + TEST_HANG_GUARD_SECS)
                if expired.is_set():
                    raise TimeoutError(f"{self.name}: launcher state never changed")
                return outcome
            finally:
                timer.cancel()

