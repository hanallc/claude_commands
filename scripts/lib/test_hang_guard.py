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


def write_process_tree(name: str) -> None:
    """Write the process tree of this test process to stderr before a hang fails the test.

    Each line gives pid, parent, process group, state, age and CPU in seconds, write calls and command.
    CPU and write calls show a process that spins with no output. The scan reads /proc and starts no process.
    A process outside the tree that shares a process group with it is listed after the tree: an orphan
    of a stopped step can keep the step's group, and its pipes, alive.
    """
    proc = Path("/proc")
    if not (proc / "uptime").is_file():
        print(f"{name}: no /proc on this machine, so no process tree", file=sys.stderr, flush=True)
        return
    ticks = os.sysconf("SC_CLK_TCK")
    uptime = float((proc / "uptime").read_text(encoding="ascii").split()[0])
    rows: dict[int, tuple[int, int, str, float, float, str, str]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue  # The process ended during the scan.
        try:
            io = (entry / "io").read_text(encoding="ascii")
            writes = next((line.split()[1] for line in io.splitlines() if line.startswith("syscw:")), "-")
        except OSError:
            writes = "-"  # Another user's process, or the process ended.
        fields = stat[stat.rindex(")") + 2:].split()
        text = command.replace(b"\0", b" ").decode(errors="replace").strip() or stat[stat.index("(") + 1:stat.rindex(")")]
        cpu = (int(fields[11]) + int(fields[12])) / ticks
        rows[int(entry.name)] = (int(fields[1]), int(fields[2]), fields[0], uptime - int(fields[19]) / ticks, cpu, writes, text)
    children: dict[int, list[int]] = {}
    for pid, (parent, *_) in rows.items():
        children.setdefault(parent, []).append(pid)
    lines = [f"{name}: process tree before the hang fails the test (pid parent pgid state age_s cpu_s syscw command)"]
    tree: set[int] = set()
    pending = [(os.getpid(), 0)]
    while pending:
        pid, depth = pending.pop()
        if (row := rows.get(pid)) is None:
            continue
        tree.add(pid)
        lines.append(f"{'  ' * depth}{_process_row(pid, row)}")
        pending.extend((child, depth + 1) for child in sorted(children.get(pid, []), reverse=True))
    # The test process shares its group with the runner, so only the groups of its descendants count.
    groups = {rows[pid][1] for pid in tree} - {os.getpgrp()}
    outside = sorted(pid for pid, row in rows.items() if pid not in tree and row[1] in groups)
    if outside:
        lines.append(f"{name}: processes outside the tree in a group of the tree")
        lines.extend(_process_row(pid, rows[pid]) for pid in outside)
    print("\n".join(lines), file=sys.stderr, flush=True)


def _process_row(pid: int, row: tuple[int, int, str, float, float, str, str]) -> str:
    parent, group, state, age, cpu, writes, text = row
    return f"{pid} {parent} {group} {state} {age:.0f} {cpu:.2f} {writes} {text[:300]}"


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
            write_process_tree(self.name)
            raise FixtureHang(f"{self.name}: synchronous fixture hang guard expired{site}")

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

