"""Run a tool's main in the test process, with the result of a child start of the same tool.

A child start of a tool costs its interpreter start and its imports. A call in the test process costs neither.
One test in each file keeps the real start of each tool; the other tests can use `call_main`.

`call_main` fits a tool whose `__main__` block is `raise SystemExit(main())`, `sys.exit(main())` or `main()`.
A tool that changes its process group, ends with `os._exit` or keeps an exit handler needs its real start.
"""
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import os
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
from typing import BinaryIO
from unittest import mock

SETTABLE_SIGNALS = tuple(number for number in signal.valid_signals() if number not in (signal.SIGKILL, signal.SIGSTOP))


class CallRefused(RuntimeError):
    """The call cannot give the result of a child start; the test keeps its real start."""


def call_main(main: Callable[[], object], argv: Sequence[str | os.PathLike[str]], *,
              env: Mapping[str, str] | None = None, cwd: str | os.PathLike[str] | None = None,
              input: str | None = None) -> subprocess.CompletedProcess[str]:
    """Call `main` as `subprocess.run([python, *argv], env=env, cwd=cwd, input=input, capture_output=True, text=True)`.

    `argv` is the `sys.argv` of the child: the tool path, then its arguments. The output of the tool's own
    children is kept too, because descriptors 1 and 2 go to private files for the call.
    """
    refuse_shared_state()
    command = [os.fspath(part) for part in argv]
    environment = dict(os.environ if env is None else env)
    with ExitStack() as stack:
        outputs = [stack.enter_context(tempfile.TemporaryFile()) for _ in range(2)]
        # A child's stdout to a pipe holds its text until a flush; its stderr writes each line.
        streams = [stack.enter_context(open(outputs[0].fileno(), "w", encoding="utf-8", closefd=False)),
                   stack.enter_context(open(outputs[1].fileno(), "w", encoding="utf-8", buffering=1, closefd=False))]
        stdin = None if input is None else stack.enter_context(input_file(input))
        stack.enter_context(process_state_kept(command, cwd))
        stack.enter_context(descriptors_moved(stdin, outputs[0], outputs[1]))
        stack.enter_context(environment_replaced(environment))
        _ = stack.enter_context(redirect_stdout(streams[0]))
        _ = stack.enter_context(redirect_stderr(streams[1]))
        if stdin is not None:
            stack.enter_context(stdin_replaced(stdin))
        returncode = run_main(main)
        for stream in streams:
            stream.flush()
        output, errors = (read_back(file) for file in outputs)
    if threading.active_count() > 1:
        raise CallRefused(f"{command[0]} left a thread running; a child start would have ended it")
    return subprocess.CompletedProcess(command, returncode, output, errors)


def refuse_shared_state() -> None:
    """Refuse a call that would see what a child cannot: another thread, or a mock in a module of `scripts`."""
    if threading.active_count() > 1:
        raise CallRefused("another thread runs; the call keeps its real start")
    for name, module in list(sys.modules.items()):
        if not name.startswith("scripts.") or name.rpartition(".")[2].startswith("test_"):
            continue
        if isinstance(module, mock.NonCallableMock):
            raise CallRefused(f"{name} is a mock; the call keeps its real start")
        namespace: dict[str, object] = vars(module)
        for attribute, value in list(namespace.items()):
            if isinstance(value, mock.NonCallableMock):
                raise CallRefused(f"{name}.{attribute} is a mock; the call keeps its real start")


def run_main(main: Callable[[], object]) -> int:
    """Give the exit code of a child that runs `raise SystemExit(main())`."""
    try:
        return exit_code(main())
    except SystemExit as error:
        return exit_code(error.code)
    except Exception:
        traceback.print_exc()
        return 1


def exit_code(code: object) -> int:
    """Map a SystemExit code to the exit code of the process, as the interpreter does."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    print(code, file=sys.stderr)
    return 1


@contextmanager
def input_file(text: str) -> Generator[BinaryIO]:
    with tempfile.TemporaryFile() as file:
        _ = file.write(text.encode())
        _ = file.seek(0)
        yield file


@contextmanager
def process_state_kept(command: list[str], cwd: str | os.PathLike[str] | None) -> Generator[None]:
    """Give the call the argv and folder of the child; restore them, the import path, the umask and the signals."""
    argv, path, folder = sys.argv, list(sys.path), os.getcwd()
    handlers = {number: signal.getsignal(number) for number in SETTABLE_SIGNALS}
    mask = os.umask(0)
    _ = os.umask(mask)
    sys.argv = list(command)
    try:
        if cwd is not None:
            os.chdir(cwd)
        yield
    finally:
        sys.argv = argv
        sys.path[:] = path
        os.chdir(folder)
        _ = os.umask(mask)
        for number, handler in handlers.items():
            if handler is not None and signal.getsignal(number) is not handler:
                _ = signal.signal(number, handler)


@contextmanager
def descriptors_moved(stdin: BinaryIO | None, stdout: BinaryIO, stderr: BinaryIO) -> Generator[None]:
    """Point descriptors 0 to 2 at the call's files, so the tool's own children use them too."""
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    targets = {number: target for number, target in ((0, stdin), (1, stdout), (2, stderr)) if target is not None}
    saved = {number: os.dup(number) for number in targets}
    try:
        for number, target in targets.items():
            _ = os.dup2(target.fileno(), number)
        yield
    finally:
        for number, copy in saved.items():
            _ = os.dup2(copy, number)
            os.close(copy)


@contextmanager
def environment_replaced(environment: dict[str, str]) -> Generator[None]:
    """Give the call exactly the child's environment; restore the test's environment after it."""
    kept = dict(os.environ)
    os.environ.clear()
    os.environ.update(environment)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(kept)


@contextmanager
def stdin_replaced(file: BinaryIO) -> Generator[None]:
    kept = sys.stdin
    with open(file.fileno(), encoding="utf-8", closefd=False) as stream:
        sys.stdin = stream
        try:
            yield
        finally:
            sys.stdin = kept


def read_back(file: BinaryIO) -> str:
    _ = file.seek(0)
    return file.read().decode()
