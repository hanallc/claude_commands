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
    wait_channel: str
    signals: str
    write_calls: str
    command: str

    def line(self) -> str:
        process = self.process
        return (f"{process.pid} {process.parent} {process.group} {process.state} {self.age_seconds:.0f} "
                f"{self.cpu_seconds:.2f} {self.wait_channel} {self.signals} {self.write_calls} {self.command[:300]}")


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


def _signal_masks(entry: Path) -> str:
    """Name the pending, blocked, ignored and caught signal masks, so a lost signal shows in the tree."""
    try:
        status = (entry / "status").read_text(encoding="ascii")
    except OSError:
        return "-"
    masks = {line.split(":")[0]: line.split()[1].lstrip("0") or "0" for line in status.splitlines()
             if line.startswith(("SigPnd:", "ShdPnd:", "SigBlk:", "SigIgn:", "SigCgt:"))}
    names = (("pnd", "SigPnd"), ("shd", "ShdPnd"), ("blk", "SigBlk"), ("ign", "SigIgn"), ("cgt", "SigCgt"))
    return ",".join(f"{short}={masks.get(field, '-')}" for short, field in names)


def _process_row(proc: Path, owner: ProcessStat, uptime: float, ticks: int) -> ProcessRow:
    with _open_process(proc / str(owner.pid), owner) as entry:
        command = (entry / "cmdline").read_bytes()
        try:
            wait_channel = (entry / "wchan").read_text(encoding="ascii").strip() or "-"
        except OSError:
            wait_channel = "-"
        signals = _signal_masks(entry)
        try:
            io = (entry / "io").read_text(encoding="ascii")
            writes = next((line.split()[1] for line in io.splitlines() if line.startswith("syscw:")), "-")
        except OSError:
            writes = "-"
    text = command.replace(b"\0", b" ").decode(errors="replace").strip()
    return ProcessRow(owner, uptime - owner.started_ticks / ticks, owner.cpu_ticks / ticks, wait_channel, signals,
                      writes, text or owner.name)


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


def process_tree(name: str) -> str:
    """Return process details for the test tree and the groups its descendants lead."""
    proc = PROC_ROOT
    if not (proc / "uptime").is_file():
        return f"{name}: no /proc on this machine, so no process tree"
    ticks = os.sysconf("SC_CLK_TCK")
    uptime = float((proc / "uptime").read_text(encoding="ascii").split()[0])
    processes = _process_stats(proc)
    root = os.getpid()
    tree = _tree_depths(processes, root)
    lines = [f"{name}: process tree at the hang (pid parent pgid state age_s cpu_s wchan signals syscw command)"]
    verified: set[int] = set()
    for pid, depth in tree.items():
        owner = processes[pid]
        if pid != root and owner.parent not in verified:
            continue
        try:
            row = _process_row(proc, owner, uptime, ticks)
        except (OSError, ValueError, IndexError):
            continue
        verified.add(pid)
        lines.append(f"{'  ' * depth}{row.line()}")
    # A verified descendant must lead the group. The runner can share the test process group.
    groups = {pid for pid in verified if pid == processes[pid].group} - {os.getpgrp()}
    outside: list[str] = []
    for pid in sorted(processes.keys() - tree.keys()):
        owner = processes[pid]
        if owner.group not in groups:
            continue
        leader = processes[owner.group]
        try:
            with _open_process(proc / str(leader.pid), leader):
                row = _process_row(proc, owner, uptime, ticks)
        except (OSError, ValueError, IndexError):
            continue
        outside.append(row.line())
    if outside:
        lines.append(f"{name}: processes outside the tree in a group of the tree")
        lines.extend(outside)
    return "\n".join(lines)


def write_process_tree(name: str) -> None:
    """Write process details for the test tree and the groups its descendants lead."""
    print(process_tree(name), file=sys.stderr, flush=True)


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

        remaining = self.remaining()
        outer_remaining, _ = signal.getitimer(signal.ITIMER_REAL)
        if 0 < outer_remaining <= remaining:
            yield
            return

        def expired(_signum: int, _frame: FrameType | None) -> None:
            # Product recovery also catches Exception. The one-shot alarm must
            # escape that boundary so recovery cannot silently consume it.
            site = (f" at {_frame.f_code.co_filename}:{_frame.f_lineno} ({_frame.f_code.co_name})"
                    if _frame is not None else "")
            failure = FixtureHang(f"{self.name}: synchronous fixture hang guard expired{site}")
            # The traceback reports the diagnostic. The handler does not write to stderr.
            try:
                failure.add_note(process_tree(self.name))
            finally:
                raise failure from None

        replaced_timer: tuple[float, tuple[float, float]] | None = None
        handler = signal.signal(signal.SIGALRM, expired)
        try:
            remaining = self.remaining()
            replaced_timer = monotonic(), signal.setitimer(signal.ITIMER_REAL, remaining)
            yield
        finally:
            if replaced_timer is not None:
                _ = signal.setitimer(signal.ITIMER_REAL, 0)
            _ = signal.signal(signal.SIGALRM, handler)
            if replaced_timer is not None:
                replaced_at, (first, interval) = replaced_timer
                if first > 0:
                    remaining = first - (monotonic() - replaced_at)
                    _ = signal.setitimer(signal.ITIMER_REAL, max(1e-6, remaining), interval)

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

