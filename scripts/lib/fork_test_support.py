"""Own forked test children, their process groups, and their output files."""

from __future__ import annotations

import errno
import multiprocessing
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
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
COMMAND_SIGNALS = signal.valid_signals() - {signal.SIGKILL, signal.SIGSTOP}


def can_fork_main() -> bool:
    """Check that the command can fork from the main thread without other threads."""
    return threading.current_thread() is threading.main_thread() and threading.active_count() == 1


def _restore_command_signals(mask: Iterable[int]) -> None:
    """Install the signal handlers of a new interpreter before enabling delivery."""
    _ = signal.set_wakeup_fd(-1)
    for number in COMMAND_SIGNALS:
        if number in (signal.SIGPIPE, signal.SIGXFSZ, getattr(signal, "SIGXFZ", None)):
            handler = signal.SIG_IGN
        elif signal.getsignal(number) == signal.SIG_IGN:
            continue
        else:
            handler = signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL
        _ = signal.signal(number, handler)
    _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)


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
                 prepare: Callable[[], None] | None, stdout: int, stderr: int, mask: Iterable[int]) -> int:
    """Set up the forked child as a new interpreter and run the command main."""
    code: int | None = 1
    try:
        _ = os.dup2(stdout, 1)
        _ = os.dup2(stderr, 2)
        os.closerange(3, os.sysconf("SC_OPEN_MAX"))
        sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
        sys.stderr = open(2, "w", buffering=1, encoding="utf-8", closefd=False)
        _restore_command_signals(mask)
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
              prepare: Callable[[], None] | None, stdout: int, stderr: int, startup_writer: int,
              new_session: bool, mask: Iterable[int]) -> None:
    status = 1
    try:
        try:
            if new_session:
                _ = os.setsid()
            else:
                os.setpgid(0, 0)
        except OSError as error:
            _ = os.write(startup_writer, str(error.errno or errno.EIO).encode())
            return
        _ = os.write(startup_writer, b"ready")
        os.close(startup_writer)
        status = _run_command(main, argv, environment, folder, prepare, stdout, stderr, mask)
    finally:
        os._exit(status)


def _text(output: bytes | bytearray) -> str:
    """Decode child output with universal newlines, as a text-mode subprocess pipe does."""
    return output.decode().replace("\r\n", "\n").replace("\r", "\n")


def _read_pipes(received: Mapping[int, bytearray], open_pipes: set[int], deadline: float) -> None:
    """Read output to end of file within the deadline."""
    if not open_pipes:
        return
    with DefaultSelector() as selector:
        for pipe in open_pipes:
            _ = selector.register(pipe, EVENT_READ)
        while open_pipes:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := selector.select(remaining)):
                raise TimeoutError("The forked test child did not close its output.")
            for key, _ in ready:
                block = os.read(key.fd, 65536)
                if block:
                    received[key.fd].extend(block)
                else:
                    _ = selector.unregister(key.fd)
                    open_pipes.remove(key.fd)


def _wait_for_exit(poll: Callable[[], int | None], deadline: float) -> int:
    """Wait for the leader's exit status from waitpid."""
    delay = 0.001
    while (status := poll()) is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("The forked test child did not finish.")
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)
    return status


@dataclass
class ForkChild(AbstractContextManager["ForkChild"]):
    """One child whose lifetime and output belong to a ForkChildren scope.

    A start child writes to output files. A start_main child writes to pipes, as a subprocess.Popen
    child with stdout=PIPE does, so a test can read its output while it runs.
    """

    _process: BaseProcess
    _stdout: TextIO
    _stderr: TextIO
    _argv: tuple[str, ...] = ()
    # The output that the pipes of a start_main child gave, and the pipes that are still open.
    _received: dict[int, bytearray] = field(default_factory=dict)
    _open: set[int] = field(default_factory=set)
    _returncode: int | None = field(init=False, default=None)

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
        if not self._received:
            raise RuntimeError("Only a start_main child has an output pipe.")
        return self._stdout

    @property
    def returncode(self) -> int | None:
        """Give the last exit status that poll or wait found."""
        return self._returncode

    def poll(self) -> int | None:
        self._returncode = self._process.exitcode
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the leader to exit without reading its output."""
        limit = TEST_HANG_GUARD_SECS if timeout is None else timeout
        try:
            return _wait_for_exit(self.poll, time.monotonic() + limit)
        except TimeoutError as error:
            raise subprocess.TimeoutExpired(list(self._argv), limit) from error

    def send_signal(self, number: int) -> None:
        """Send a signal to the child; after the child exits, do nothing, as subprocess.Popen does."""
        if self.poll() is None:
            with suppress(ProcessLookupError):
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
            output = self._received.get(self._stdout.fileno())
            errors = None if self._stderr is self._stdout else self._received.get(self._stderr.fileno())
            raise subprocess.TimeoutExpired(list(self._argv), wait,
                                            bytes(output) if output else None,
                                            bytes(errors) if errors else None) from error
        return result.stdout, result.stderr

    def result(self, timeout: float = TEST_HANG_GUARD_SECS) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + timeout
        _read_pipes(self._received, self._open, deadline)
        status = _wait_for_exit(self.poll, deadline)
        if self._received:
            output = _text(self._received[self._stdout.fileno()])
            errors = "" if self._stderr is self._stdout else _text(self._received[self._stderr.fileno()])
            return subprocess.CompletedProcess(list(self._argv), status, output, errors)
        _ = self._stdout.seek(0)
        output = self._stdout.read()
        # A child with combined output writes stderr to the stdout file.
        if self._stderr is self._stdout:
            return subprocess.CompletedProcess([], status, output, "")
        _ = self._stderr.seek(0)
        return subprocess.CompletedProcess([], status, output, self._stderr.read())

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
            try:
                _ = self.wait(TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                self.kill()
                _ = self.wait(TEST_HANG_GUARD_SECS)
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
        """Start a command with output pipes and an independent process group.

        The child leads a new session if new_session is true.
        Use a new interpreter when can_fork_main is false.
        """
        stdout, output_writer = self._output_pipe()
        stderr, errors_writer = (stdout, output_writer) if combined_output else self._output_pipe()
        reader, writer = self.pipe()
        _ = sys.stdout.flush()
        _ = sys.stderr.flush()
        try:
            with fork_guard if fork_guard is not None else nullcontext():
                if not can_fork_main():
                    raise RuntimeError("Use a new interpreter to start a command from a multithreaded test.")
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, COMMAND_SIGNALS)
                try:
                    process = self._context.Process(target=_run_main, args=(
                        main, tuple(argv), dict(environment), folder, prepare, output_writer, errors_writer, writer,
                        new_session, mask))
                    pipes = {stdout.fileno(), stderr.fileno()}
                    child = ForkChild(process, stdout, stderr, tuple(argv), {pipe: bytearray() for pipe in pipes}, pipes)
                    _ = self._scope.enter_context(child)
                    process.start()
                finally:
                    _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        finally:
            for descriptor in (writer, output_writer, errors_writer):
                self._close_descriptor(descriptor)
        try:
            with DefaultSelector() as selector:
                _ = selector.register(reader, EVENT_READ)
                if not selector.select(TEST_HANG_GUARD_SECS):
                    raise TimeoutError("The forked test child did not start its process group.")
                startup = os.read(reader, 32)
        finally:
            self._close_descriptor(reader)
        if startup != b"ready":
            operation = "setsid" if new_session else "setpgid"
            if not startup:
                raise OSError(f"{operation}: the forked test child closed the startup pipe.")
            code = int(startup)
            raise OSError(code, f"{operation}: {os.strerror(code)}")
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
    pid = -1
    try:
        with fork_guard if fork_guard is not None else nullcontext():
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, COMMAND_SIGNALS)
            try:
                pid = os.fork()
            finally:
                if pid != 0:
                    _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    except BaseException:
        if pid == 0:
            os._exit(1)
        for descriptor in (output_read, output_write, errors_read, errors_write):
            os.close(descriptor)
        if pid > 0:
            os.kill(pid, signal.SIGKILL)
            _ = os.waitpid(pid, 0)
        raise
    if pid == 0:
        status = 1
        try:
            status = _run_command(main, argv, environment, folder, prepare, output_write,
                                  output_write if combined_output else errors_write, mask)
        finally:
            os._exit(status)
    os.close(output_write)
    os.close(errors_write)
    read = {output_read: bytearray(), errors_read: bytearray()}
    deadline = time.monotonic() + timeout

    def poll() -> int | None:
        waited, status = os.waitpid(pid, os.WNOHANG)
        return os.waitstatus_to_exitcode(status) if waited else None

    try:
        _read_pipes(read, set(read), deadline)
        status = _wait_for_exit(poll, deadline)
    except BaseException as error:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        _ = os.waitpid(pid, 0)
        if isinstance(error, TimeoutError):
            raise subprocess.TimeoutExpired(list(argv), timeout,
                                            bytes(read[output_read]) or None, bytes(read[errors_read]) or None) from error
        raise
    finally:
        for stream in read:
            os.close(stream)
    output, errors = (_text(read[stream]) for stream in (output_read, errors_read))
    return subprocess.CompletedProcess(list(argv), status, output, errors)
