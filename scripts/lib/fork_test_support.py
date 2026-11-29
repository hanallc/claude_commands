"""Own forked test children, their process groups, and their output files."""

from __future__ import annotations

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
from dataclasses import dataclass, field
from multiprocessing.context import ForkContext
from multiprocessing.process import BaseProcess
from tempfile import TemporaryFile
from types import TracebackType
from typing import TextIO, cast, override

from scripts.lib.process_group import send_process_group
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


def _run_command(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path,
                 prepare: Callable[[], None] | None, stdout: int, stderr: int, keep: int | None = None) -> int:
    """Run a command main in this forked child as a new interpreter runs it, and return its exit status.

    The child keeps only the standard streams, gets the default signal handlers of a new interpreter,
    and gets the given environment, folder and argv. Before it returns, it waits for its own threads
    that are not daemon threads, as an interpreter does. The keep descriptor stays open until the exit.
    """
    code: int | None = 1
    try:
        _ = os.dup2(stdout, 1)
        _ = os.dup2(stderr, 2)
        if keep is None:
            os.closerange(3, os.sysconf("SC_OPEN_MAX"))
        else:
            os.closerange(3, keep)
            os.closerange(keep + 1, os.sysconf("SC_OPEN_MAX"))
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
    return code or 0


def _run_main(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path,
              prepare: Callable[[], None] | None, stdout: int, stderr: int, exit_writer: int,
              new_session: bool) -> None:
    status = 1
    try:
        if new_session:
            # As with start_new_session, the child leads a new session before the parent goes on.
            _ = os.setsid()
            _ = os.write(exit_writer, b"1")
        else:
            os.setpgid(0, 0)
        status = _run_command(main, argv, environment, folder, prepare, stdout, stderr, keep=exit_writer)
    finally:
        os._exit(status)


def _text(output: bytes | bytearray) -> str:
    """Decode child output with universal newlines, as a text-mode subprocess pipe does."""
    return output.decode().replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class ForkChild(AbstractContextManager["ForkChild"]):
    """One child whose lifetime and output belong to a ForkChildren scope.

    A start child writes to output files. A start_main child writes to pipes, as a subprocess.Popen
    child with stdout=PIPE does, so a test can read its output while it runs.
    """

    _process: BaseProcess
    _stdout: TextIO
    _stderr: TextIO
    # The read end of a pipe whose write end only the child holds: it reads end of file at the exit.
    # A child that closes all other descriptors also closes the end that Process.join waits on.
    # Only a start_main child has it.
    _exit_reader: int | None = None
    # The output that the pipes of a start_main child gave, and the pipes that are still open.
    _received: dict[int, bytearray] = field(default_factory=dict)
    _open: set[int] = field(default_factory=set)

    @property
    def pid(self) -> int:
        pid = self._process.pid
        if pid is None:
            raise RuntimeError("The child has not started.")
        return pid

    def is_alive(self) -> bool:
        return self._process.is_alive()

    @property
    def stdout(self) -> TextIO:
        """The read end of the stdout pipe of a start_main child, as subprocess.Popen.stdout gives it."""
        if self._exit_reader is None:
            raise RuntimeError("Only a start_main child has an output pipe.")
        return self._stdout

    @property
    def returncode(self) -> int | None:
        """The exit status as subprocess.Popen gives it: None while the child runs, -N after signal N."""
        return self._process.exitcode

    def poll(self) -> int | None:
        return self._process.exitcode

    def send_signal(self, number: int) -> None:
        """Send a signal to the child; after the child exits, do nothing, as subprocess.Popen does."""
        if self._process.exitcode is None:
            os.kill(self.pid, number)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        """Wait for the exit and give the output, as subprocess.Popen.communicate does."""
        wait = TEST_HANG_GUARD_SECS if timeout is None else timeout
        try:
            result = self.result(wait)
        except TimeoutError as error:
            raise subprocess.TimeoutExpired([], wait) from error
        return result.stdout, result.stderr

    def result(self, timeout: float = TEST_HANG_GUARD_SECS) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + timeout
        if self._exit_reader is not None:
            self._read_pipes(deadline)
            if (self._process.exitcode is None
                    and not select([self._exit_reader], [], [], max(0.0, deadline - time.monotonic()))[0]):
                raise TimeoutError("The forked test child did not finish.")
        self._process.join(timeout=max(0.0, deadline - time.monotonic()))
        status = self._process.exitcode
        if status is None:
            raise TimeoutError("The forked test child did not finish.")
        if self._exit_reader is not None:
            output = _text(self._received[self._stdout.fileno()])
            errors = "" if self._stderr is self._stdout else _text(self._received[self._stderr.fileno()])
            return subprocess.CompletedProcess([], status, output, errors)
        _ = self._stdout.seek(0)
        output = self._stdout.read()
        # A child with combined output writes stderr to the stdout file.
        if self._stderr is self._stdout:
            return subprocess.CompletedProcess([], status, output, "")
        _ = self._stderr.seek(0)
        return subprocess.CompletedProcess([], status, output, self._stderr.read())

    def _read_pipes(self, deadline: float) -> None:
        """Read the output pipes to end of file, as subprocess.Popen.communicate does, and keep what they gave."""
        while self._open:
            ready = select(list(self._open), [], [], max(0.0, deadline - time.monotonic()))[0]
            if not ready:
                raise TimeoutError("The forked test child did not close its output.")
            for stream in ready:
                block = os.read(stream, 65536)
                self._received[stream] += block
                if not block:
                    self._open.remove(stream)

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
            self._set_group(child)
        finally:
            for descriptor in passed:
                self._close_descriptor(descriptor)
        return child

    def start_main(self, main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str],
                   folder: Path, *, combined_output: bool = False, new_session: bool = False,
                   prepare: Callable[[], None] | None = None,
                   fork_guard: AbstractContextManager[object] | None = None) -> ForkChild:
        """Start a command main in a live forked child in place of a new interpreter.

        The child is set up as forked_main sets it up, and the call returns while it runs.
        Its stdout and stderr are pipes, as with `stdout=subprocess.PIPE, stderr=subprocess.PIPE`.
        With combined_output, stderr goes to the stdout pipe, as with `stderr=subprocess.STDOUT`.
        With new_session, the child leads a new session, as with `start_new_session=True`;
        else it leads a new process group. The parent holds fork_guard only for the fork.
        """
        stdout, output_writer = self._output_pipe()
        stderr, errors_writer = (stdout, output_writer) if combined_output else self._output_pipe()
        reader, writer = self.pipe()
        process = self._context.Process(target=_run_main, args=(
            main, tuple(argv), dict(environment), folder, prepare, output_writer, errors_writer, writer,
            new_session))
        pipes = {stdout.fileno(), stderr.fileno()}
        child = ForkChild(process, stdout, stderr, reader, {pipe: bytearray() for pipe in pipes}, pipes)
        _ = self._scope.enter_context(child)
        _ = sys.stdout.flush()
        _ = sys.stderr.flush()
        with fork_guard if fork_guard is not None else nullcontext():
            process.start()
        for descriptor in (writer, output_writer, errors_writer):
            self._close_descriptor(descriptor)
        if not new_session:
            self._set_group(child)
            return child
        # The child writes one byte after setsid; an empty read means that it exited first.
        if not select([reader], [], [], TEST_HANG_GUARD_SECS)[0]:
            raise TimeoutError("The forked test child did not start its session.")
        _ = os.read(reader, 1)
        return child

    def _output_pipe(self) -> tuple[TextIO, int]:
        """Give the read end as a file that the scope closes, and the write end as a descriptor that the scope owns."""
        reader, writer = self.pipe()
        self._descriptors.remove(reader)
        stream = self._scope.enter_context(open(reader, encoding="utf-8"))
        self._streams.append(stream)
        return stream, writer

    @staticmethod
    def _set_group(child: ForkChild) -> None:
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


def forked_main(main: Callable[[], int | None], argv: Sequence[str], environment: Mapping[str, str], folder: Path, *,
                timeout: float, combined_output: bool = False,
                prepare: Callable[[], None] | None = None,
                fork_guard: AbstractContextManager[object] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command main in a forked child in place of a new interpreter.

    The child has its own pid, only the standard streams, the default signal handlers of a new
    interpreter, and the given environment, folder and argv. Locks and process checks see a
    separate process; the child does not import the modules again. With combined_output,
    stderr goes to the stdout pipe, as with `stderr=subprocess.STDOUT`. At the deadline the
    child gets SIGKILL and the call raises subprocess.TimeoutExpired, as `subprocess.run` does.
    The child reads its temp folder from its own environment and has the startup warning filters.
    Before it exits, it waits for its own threads that are not daemon threads, as an interpreter does.
    The parent holds fork_guard only for the fork, so a fixture thread can stop at a point with no lock.
    """
    output_read, output_write = os.pipe()
    errors_read, errors_write = os.pipe()
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    with fork_guard if fork_guard is not None else nullcontext():
        pid = os.fork()
    if pid == 0:
        status = 1
        try:
            status = _run_command(main, argv, environment, folder, prepare, output_write,
                                  output_write if combined_output else errors_write)
        finally:
            os._exit(status)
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
    output, errors = (_text(read[stream]) for stream in (output_read, errors_read))
    return subprocess.CompletedProcess(list(argv), os.waitstatus_to_exitcode(status), output, errors)
