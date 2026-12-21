"""Own forked test children, their process groups, and their output files."""

from __future__ import annotations

import errno
import multiprocessing
import os
from pathlib import Path
from select import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from multiprocessing.context import ForkContext
from multiprocessing.process import BaseProcess
from tempfile import TemporaryFile
from types import TracebackType
from typing import TextIO, cast, overload, override

from scripts.lib.process_group import send_process_group, watch_process_exit
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

# The test runner changes the warning filters only when it runs the tests, after this import.
STARTUP_WARNING_FILTERS = tuple(warnings.filters)


def _run(action: Callable[[], int], stdout: TextIO, stderr: TextIO, close_fds: tuple[int, ...]) -> None:
    status = 1
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                os.setpgid(0, 0)
                for descriptor in close_fds:
                    os.close(descriptor)
                _ = os.dup2(stdout.fileno(), 1)
                _ = os.dup2(stderr.fileno(), 2)
                status = action()
            except SystemExit as error:
                status = error.code if isinstance(error.code, int) else 0 if error.code is None else 1
                if isinstance(error.code, str):
                    print(error.code, file=stderr)
            except BaseException:
                traceback.print_exc(file=stderr)
            finally:
                stdout.flush()
                stderr.flush()
    finally:
        os._exit(status)


@dataclass(frozen=True)
class ForkChild(AbstractContextManager["ForkChild"]):
    """One child whose lifetime and output files belong to a ForkChildren scope."""

    _process: BaseProcess
    _stdout: TextIO
    _stderr: TextIO

    @property
    def pid(self) -> int:
        pid = self._process.pid
        if pid is None:
            raise RuntimeError("The child has not started.")
        return pid

    def is_alive(self) -> bool:
        return self._process.is_alive()

    def result(self, timeout: float = TEST_HANG_GUARD_SECS) -> subprocess.CompletedProcess[str]:
        self._process.join(timeout=timeout)
        status = self._process.exitcode
        if status is None:
            raise TimeoutError("The forked test child did not finish.")
        _ = self._stdout.seek(0)
        _ = self._stderr.seek(0)
        return subprocess.CompletedProcess([], status, self._stdout.read(), self._stderr.read())

    @override
    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        del kind, error, trace
        pid = self._process.pid
        if pid is None:
            self._process.close()
            return
        try:
            try:
                send_process_group(pid, signal.SIGKILL)
            except ProcessLookupError:
                if self._process.is_alive():
                    self._process.kill()
        finally:
            self._process.join(timeout=TEST_HANG_GUARD_SECS)
            if self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=TEST_HANG_GUARD_SECS)
            if self._process.is_alive():
                raise TimeoutError("The forked test child did not stop.")
            self._process.close()


class ForkChildren(AbstractContextManager["ForkChildren"]):
    """Release all children and descriptors when the test leaves this scope."""

    def __init__(self) -> None:
        self._scope: ExitStack = ExitStack()
        self._context: ForkContext = multiprocessing.get_context("fork")
        self._descriptors: set[int] = set()
        self._streams: list[TextIO] = []

    @override
    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> bool | None:
        return self._scope.__exit__(kind, error, trace)

    def _close_descriptor(self, descriptor: int) -> None:
        if descriptor in self._descriptors:
            self._descriptors.remove(descriptor)
            os.close(descriptor)

    def pipe(self) -> tuple[int, int]:
        """Own both pipe descriptors before a child can start."""
        reader, writer = os.pipe()
        self._descriptors.update((reader, writer))
        _ = self._scope.callback(self._close_descriptor, reader)
        _ = self._scope.callback(self._close_descriptor, writer)
        return reader, writer

    def start(self, action: Callable[[], int], *, close_fds: Iterable[int] = (),
              pass_fds: Iterable[int] = ()) -> ForkChild:
        """Keep passed descriptors in the child and close them in the parent."""
        stdout = self._scope.enter_context(TemporaryFile(mode="w+"))
        stderr = self._scope.enter_context(TemporaryFile(mode="w+"))
        passed = tuple(pass_fds)
        inherited = self._descriptors | {stream.fileno() for stream in self._streams if not stream.closed}
        inherited.difference_update(passed)
        inherited.update(close_fds)
        self._streams.extend((stdout, stderr))
        process = self._context.Process(target=_run, args=(action, stdout, stderr, tuple(sorted(inherited))))
        child = ForkChild(process, stdout, stderr)
        _ = self._scope.enter_context(child)
        try:
            process.start()
            try:
                os.setpgid(child.pid, child.pid)
            except ProcessLookupError:
                pass
            except PermissionError:
                try:
                    group = os.getpgid(child.pid)
                except ProcessLookupError:
                    pass
                else:
                    if group != child.pid:
                        raise
        finally:
            for descriptor in passed:
                self._close_descriptor(descriptor)
        return child


@dataclass
class ForkLeader:
    """The parent watches the leader before it stops the group and reaps the child."""

    pid: int
    args: list[str]
    returncode: int | None = None
    stdin: None = None
    stdout: None = None
    stderr: None = None

    def wait(self, timeout: float) -> int:
        if self.returncode is None:
            with watch_process_exit(self.pid, self.args) as await_exit:
                await_exit(timeout)
            _, status = os.waitpid(self.pid, 0)
            self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode


@dataclass(frozen=True)
class GroupStreams:
    """The caller owns the files and the descriptors that the group leader inherits."""

    stdin: TextIO
    stdout: TextIO
    stderr: TextIO
    pass_fds: tuple[int, ...]
    start_new_session: bool = False


@dataclass(frozen=True)
class _Capture:
    timeout: float
    output: tuple[int, int]
    errors: tuple[int, int]


def _fork_session(folder: Path) -> int:
    """Return the child PID after the child starts its session and enters the folder."""
    reader, writer = os.pipe()
    try:
        pid = os.fork()
    except BaseException:
        os.close(reader)
        os.close(writer)
        raise
    if pid == 0:
        try:
            os.close(reader)
            try:
                os.setsid()
                os.chdir(folder)
            except OSError as error:
                _ = os.write(writer, str(error.errno or errno.EIO).encode())
                os._exit(1)
            _ = os.write(writer, b"0")
            os.close(writer)
        except BaseException:
            os._exit(1)
        return 0
    try:
        os.close(writer)
        writer = -1
        status = os.read(reader, 32)
        os.close(reader)
        reader = -1
        if status != b"0":
            number = int(status) if status else errno.EIO
            raise OSError(number, os.strerror(number))
        return pid
    except BaseException:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        _ = os.waitpid(pid, 0)
        for descriptor in (writer, reader):
            if descriptor >= 0:
                with suppress(OSError):
                    os.close(descriptor)
        raise


@overload
def forked_main(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path, *,
                timeout: float, combined_output: bool = False,
                prepare: Callable[[], None] | None = None,
                fork_guard: AbstractContextManager[object] | None = None) -> subprocess.CompletedProcess[str]: ...


@overload
def forked_main(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path, *,
                group: GroupStreams) -> ForkLeader: ...


def forked_main(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path, *,
                timeout: float | None = None, group: GroupStreams | None = None,
                combined_output: bool = False,
                prepare: Callable[[], None] | None = None,
                fork_guard: AbstractContextManager[object] | None = None
                ) -> subprocess.CompletedProcess[str] | ForkLeader:
    """Run a command main in a forked child in place of a new interpreter.

    With group streams, return the unreaped leader. The caller must enforce the deadline and call stop_process_group.
    The child keeps the lock descriptors and uses the caller's files for its standard streams.
    With GroupStreams.start_new_session, the child owns its session before the caller receives the leader.

    Otherwise the child has its own pid, only the standard streams, the default signal handlers of a new
    interpreter, and the given environment, folder and argv. Locks and process checks see a
    separate process; the child does not import the modules again. With combined_output,
    stderr goes to the stdout pipe, as with `stderr=subprocess.STDOUT`. At the deadline the
    child gets SIGKILL and the call raises subprocess.TimeoutExpired, as `subprocess.run` does.
    The child reads its temp folder from its own environment and has the startup warning filters.
    Before it exits, it waits for its own threads that are not daemon threads, as an interpreter does.
    The parent holds fork_guard only for the fork, so a fixture thread can stop at a point with no lock.
    """
    if group is not None:
        streams = group
    elif timeout is not None:
        streams = _Capture(timeout, os.pipe(), os.pipe())
    else:
        raise TypeError("A synchronous call requires a timeout.")
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    start_new_session = group is not None and group.start_new_session
    with fork_guard if fork_guard is not None else nullcontext():
        pid = _fork_session(folder) if start_new_session else os.fork()
    if pid == 0:
        code: int | None = 1
        try:
            first = 3
            if isinstance(streams, _Capture):
                _ = os.dup2(streams.output[1], 1)
                _ = os.dup2(streams.output[1] if combined_output else streams.errors[1], 2)
            else:
                if not start_new_session:
                    os.setpgid(0, 0)
                for target, stream in enumerate((streams.stdin, streams.stdout, streams.stderr)):
                    _ = os.dup2(stream.fileno(), target)
                for fd in sorted(set(streams.pass_fds)):
                    os.closerange(first, fd)
                    os.set_inheritable(fd, True)
                    first = fd + 1
            os.closerange(first, os.sysconf("SC_OPEN_MAX"))
            if group is not None:
                sys.stdin = open(0, encoding="utf-8", closefd=False)
            # A new interpreter starts with the default handlers, not the handlers of the test runner.
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGALRM, signal.SIGUSR1, signal.SIGUSR2):
                if signal.getsignal(number) != signal.SIG_IGN:
                    _ = signal.signal(number, signal.SIG_DFL)
            if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
                _ = signal.signal(signal.SIGINT, signal.default_int_handler)
            sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
            sys.stderr = open(2, "w", buffering=1, encoding="utf-8", closefd=False)
            os.environ.clear()
            os.environ.update(environment)
            tempfile.tempdir = None
            warnings.resetwarnings()
            # The filters are a list at run time; the type stubs give a Sequence.
            cast(list[object], warnings.filters).extend(STARTUP_WARNING_FILTERS)
            if not start_new_session:
                os.chdir(folder)
            sys.argv = list(argv)
            if prepare is not None:
                prepare()
            code = main()
        except SystemExit as stop:
            if isinstance(stop.code, int) or stop.code is None:
                code = stop.code
            else:
                print(stop.code, file=sys.stderr)
        except BaseException:
            traceback.print_exc()
        finally:
            for thread in threading.enumerate():
                if thread is not threading.current_thread() and not thread.daemon:
                    thread.join()
            with suppress(OSError, ValueError):
                _ = sys.stdout.flush()
                _ = sys.stderr.flush()
            os._exit(code or 0)
    if isinstance(streams, GroupStreams):
        if start_new_session:
            return ForkLeader(pid, list(argv))
        # Both sides set the group so the caller can signal it as soon as this function returns.
        try:
            os.setpgid(pid, pid)
        except ProcessLookupError:
            pass
        except OSError:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            _ = os.waitpid(pid, 0)
            raise
        return ForkLeader(pid, list(argv))
    timeout = streams.timeout
    output_read, output_write = streams.output
    errors_read, errors_write = streams.errors
    os.close(output_write)
    os.close(errors_write)
    read = {output_read: bytearray(), errors_read: bytearray()}
    open_streams = set(read)
    deadline = time.monotonic() + timeout
    try:
        while open_streams:
            ready = select(list(open_streams), [], [], max(0.0, deadline - time.monotonic()))[0]
            if not ready:
                os.kill(pid, signal.SIGKILL)
                raise subprocess.TimeoutExpired(list(argv), timeout)
            for stream in ready:
                block = os.read(stream, 65536)
                read[stream] += block
                if not block:
                    open_streams.remove(stream)
    finally:
        for stream in read:
            os.close(stream)
        _, status = os.waitpid(pid, 0)
    output, errors = (read[stream].decode().replace("\r\n", "\n").replace("\r", "\n")
                      for stream in (output_read, errors_read))
    return subprocess.CompletedProcess(list(argv), os.waitstatus_to_exitcode(status), output, errors)
