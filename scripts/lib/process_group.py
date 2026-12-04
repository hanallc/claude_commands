"""Validate process-group ids before sending a signal."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from inspect import getsource
from math import inf
from pathlib import Path
from typing import IO

STOP_WAIT_SECONDS = 10
LEADER_CHECK_SECONDS = 0.01


class NotDescendantProcess(ProcessLookupError):
    """The process has no parent chain to the caller."""


class ChangedProcessIdentity(ProcessLookupError):
    """The process or its parent changed during the ownership check."""


@dataclass(frozen=True)
class ProcessParentLink:
    parent: int
    start_ticks: int


def _read_process_parent(pid: int) -> ProcessParentLink:
    try:
        raw = (Path("/proc") / str(pid) / "stat").read_bytes()
    except FileNotFoundError as error:
        raise ProcessLookupError(f"process {pid} exited") from error
    _, close, tail = raw.rpartition(b")")
    fields = tail.split()
    if not close or len(fields) <= 19 or not fields[1].isdigit() or not fields[19].isdigit():
        raise ProcessLookupError(f"cannot read the parent and start of process {pid}")
    if fields[0] in {b"Z", b"X", b"x"}:
        raise ProcessLookupError(f"process {pid} exited")
    return ProcessParentLink(int(fields[1]), int(fields[19]))


def open_descendant_pidfd(pid: int) -> int:
    """Open a pidfd after proving that the process belongs to the caller."""
    owner = os.getpid()
    if type(pid) is not int or pid <= 1 or pid == owner:
        raise NotDescendantProcess(f"process {pid} is not a child of {owner}")
    link = _read_process_parent(pid)
    descriptor = os.pidfd_open(pid)
    try:
        chain = {pid: link}
        while link.parent != owner:
            if link.parent <= 1 or link.parent in chain:
                raise NotDescendantProcess(f"process {pid} is not a child of {owner}")
            parent = link.parent
            ancestor = _read_process_parent(parent)
            if ancestor.start_ticks > link.start_ticks:
                raise ChangedProcessIdentity(f"the parent of process {pid} changed")
            chain[parent] = ancestor
            link = ancestor
        # Check the target last, after confirming its ancestors still match.
        for member in reversed(chain):
            if _read_process_parent(member) != chain[member]:
                raise ChangedProcessIdentity(f"process {member} changed during the ownership check")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def signal_descendant(pid: int, signum: int) -> None:
    """Send a signal through a pidfd for a descendant of the caller."""
    descriptor = open_descendant_pidfd(pid)
    try:
        signal.pidfd_send_signal(descriptor, signum)
    finally:
        os.close(descriptor)


def _kill_fixture_pidfd(descriptor: int) -> None:
    with suppress(ProcessLookupError):
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)


def _register_darwin_fixture_cleanup(cleanup: ExitStack, pids: Iterable[int]) -> None:
    from scripts.message import darwin_test_processes as darwin

    owner = os.getpid()
    identities = [identity for pid in pids if type(pid) is int and pid > 1 and pid != owner
                  and (identity := darwin.identity(pid)) is not None]
    if not identities:
        return
    table = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid="], text=True, timeout=5)
    parents: dict[int, int] = {}
    for line in table.splitlines():
        pid, parent = map(int, line.split())
        parents[pid] = parent
    for identity in identities:
        pid = identity.pid
        seen = {pid}
        while (parent := parents.get(pid, 0)) > 1 and parent not in seen:
            if parent == owner:
                current = darwin.identity(identity.pid)
                if current is not None and current.unique_id == identity.unique_id:
                    _ = cleanup.callback(darwin.signal_identity, identity, signal.SIGKILL)
                break
            seen.add(parent)
            pid = parent


@contextmanager
def fixture_process_cleanup(pids: Iterable[int]) -> Generator[None]:
    """Stop the original fixture processes through their verified identities."""
    with ExitStack() as cleanup:
        if sys.platform == "linux":
            for pid in pids:
                try:
                    descriptor = open_descendant_pidfd(pid)
                except ProcessLookupError:
                    continue
                _ = cleanup.callback(os.close, descriptor)
                _ = cleanup.callback(_kill_fixture_pidfd, descriptor)
        elif sys.platform == "darwin":
            _register_darwin_fixture_cleanup(cleanup, pids)
        yield


@contextmanager
def fixture_process_lifeline(path: Path) -> Generator[None]:
    """Let fixture processes exit when their private FIFO closes."""
    os.mkfifo(path)
    try:
        control = path.open("r+b", buffering=0)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    with control:
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def check_process_group(pid: object) -> int:
    """Refuse special ids, non-integers and the caller's own group."""
    if type(pid) is not int:
        raise ValueError("process group pid must be a real int")
    if pid <= 1:
        raise ValueError("process group pid must be greater than 1")
    if pid == os.getpgrp():
        raise ValueError("refusing to signal the caller's own process group")
    return pid


def send_process_group(pid: object, signum: int) -> None:
    """Send a signal to a checked group."""
    _send_checked_group(check_process_group(pid), signum)


def terminate_owned_process_group() -> None:
    """Send SIGTERM to the group that the caller leads."""
    pid = os.getpid()
    if pid <= 1 or pid != os.getpgrp():
        raise ValueError("the caller must lead its process group")
    _send_checked_group(pid, signal.SIGTERM)


def run_process_group(command: Sequence[str], *, timeout: float,
                      env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command in its own group and stop the whole group when it exits, fails or times out.

    A browser leaves helper processes after its own exit or a timeout.
    Output goes to files, so a helper that keeps a pipe open cannot delay the result.
    """
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        # No context manager: its exit waits for the leader with no time limit.
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env, start_new_session=True)
        try:
            wait_for_group_leader_exit(process, timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            stop_process_group(process)
        result = subprocess.CompletedProcess(list(command), process.returncode, _text(stdout), _text(stderr))
    if timed_out:
        raise subprocess.TimeoutExpired(list(command), timeout, result.stdout, result.stderr)
    return result


@contextmanager
def watch_group_leader_exit(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> Generator[Callable[[float], None]]:
    """Open an exit watch while the caller still owns the unreaped leader.

    Start cleanup only after this context opens. The wait uses the registered process identity.
    """
    if process.returncode is not None:
        raise ChildProcessError("the group leader was reaped")
    with watch_process_exit(process.pid, process.args) as wait_for_exit:
        yield wait_for_exit


@contextmanager
def watch_process_exit(pid: int, command: str | bytes | os.PathLike[str] | os.PathLike[bytes]
                       | Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]]
                       ) -> Generator[Callable[[float], None]]:
    """Open an exit watch on a live process. The caller keeps its PID from reuse until the watch opens."""
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                                 flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
            try:
                _ = queue.control([event], 0, 0)
                registered = True
            except ProcessLookupError:
                registered = False

            def wait_on_queue(timeout: float) -> None:
                if registered and not queue.control(None, 1, None if timeout == inf else timeout):
                    raise subprocess.TimeoutExpired(command, timeout)

            yield wait_on_queue
        return
    descriptor = os.pidfd_open(pid)
    try:
        events = select.poll()
        events.register(descriptor, select.POLLIN)

        def wait_on_pidfd(timeout: float) -> None:
            if not events.poll(None if timeout == inf else timeout * 1000):
                raise subprocess.TimeoutExpired(command, timeout)

        yield wait_on_pidfd
    finally:
        os.close(descriptor)


def wait_for_group_leader_exit(process: subprocess.Popen[str] | subprocess.Popen[bytes], timeout: float = inf) -> None:
    """Wait for the leader to exit and leave it available for group cleanup."""
    if not hasattr(os, "waitid") and sys.platform == "darwin":
        with watch_group_leader_exit(process) as wait_for_exit:
            wait_for_exit(timeout)
        return
    deadline = time.monotonic() + timeout
    flags = os.WEXITED | os.WNOWAIT
    if timeout != inf:
        flags |= os.WNOHANG
    while True:
        status = os.waitid(os.P_PID, process.pid, flags)
        if status is not None and status.si_code in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(LEADER_CHECK_SECONDS, remaining))


def group_leader_has_exited(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> bool:
    """Check for exit and let group cleanup reap the leader."""
    if process.returncode is not None:
        return True
    try:
        wait_for_group_leader_exit(process, timeout=0)
    except subprocess.TimeoutExpired:
        return False
    except ChildProcessError:
        return True
    return True


def _signal_unreaped_leader(process: subprocess.Popen[str] | subprocess.Popen[bytes], signum: int) -> None:
    if process.returncode is not None:
        raise ChildProcessError
    if hasattr(os, "waitid"):
        _ = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    with suppress(ProcessLookupError):
        send_process_group(process.pid, signum)


def stop_process_group(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
    """Stop a private group, reap its leader, and close its pipes. The caller owns reaping."""
    try:
        with suppress(ChildProcessError):
            _signal_unreaped_leader(process, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                wait_for_group_leader_exit(process, STOP_WAIT_SECONDS)
            _signal_unreaped_leader(process, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            _ = process.wait(timeout=STOP_WAIT_SECONDS)
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _text(stream: IO[bytes]) -> str:
    _ = stream.seek(0)
    return stream.read().decode(errors="replace")


def _send_checked_group(group: int, signum: int) -> None:
    os.killpg(group, signum)


def process_group_signal_source() -> str:
    """Return three definitions for remote callers. Call send_process_group and never call _send_checked_group."""
    return "\n\n".join(getsource(function) for function in (check_process_group, _send_checked_group, send_process_group))


def main(argv: Sequence[str]) -> int:
    """CLI: process_group.py PID SIGNAL (TERM, SIGTERM or a signal number)."""
    if len(argv) != 2:
        print("usage: process_group.py PID SIGNAL", file=sys.stderr)
        return 2
    try:
        pid = int(argv[0])
        name = argv[1]
        if name.isdecimal():
            signum = int(name)
        else:
            signum = signal.Signals[name if name.startswith("SIG") else "SIG" + name].value
        send_process_group(pid, signum)
    except ProcessLookupError:
        return 3
    except (ValueError, KeyError, OSError) as error:
        print(f"process_group: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
