"""Protect the account's live message files in Python tests and their children."""
from __future__ import annotations

import os
import pwd
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

_MAC = os.uname().sysname == "Darwin"
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC | os.O_CREAT
_DIRECTORY_ARGUMENT = {"os.mkdir": 2, "os.remove": 1, "os.rmdir": 1, "os.chmod": 2,
                       "os.chown": 3, "os.utime": 3, "os.truncate": -1}
_live: tuple[str, ...] = ()
_failures: list[str] = []
_open_directory = ContextVar("open_directory", default=-1)
_open = os.open
_readlink = os.readlink
_close = os.close
_path_flag = getattr(os, "O_PATH", 0)


def _open_at(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, mode: int = 0o777,
             *, dir_fd: int | None = None) -> int:
    # The Python open event omits dir_fd. Preserve it for the audit hook.
    if dir_fd is None:
        return _open(path, flags, mode)
    token = _open_directory.set(dir_fd)
    try:
        return _open(path, flags, mode, dir_fd=dir_fd)
    finally:
        _open_directory.reset(token)


def _descriptor_path(descriptor: int) -> str:
    if _MAC:
        import fcntl

        return os.fsdecode(fcntl.fcntl(descriptor, 50, bytes(1024)).partition(b"\0")[0])
    return f"/proc/self/fd/{descriptor}"


def _resolved(path: str) -> str:
    # The kernel resolves existing paths without the test's replacement file functions.
    if _path_flag:
        try:
            descriptor = _open(path, _path_flag | os.O_CLOEXEC)
            try:
                target = _readlink(f"/proc/self/fd/{descriptor}")
                if target.startswith("/") and not target.endswith(" (deleted)"):
                    return target
            finally:
                _close(descriptor)
        except (OSError, ValueError):
            pass
    return os.path.realpath(path)


def _check(value: object, directory: object = -1) -> None:
    if isinstance(value, int):
        try:
            path = _descriptor_path(value)
        except OSError:
            # Pipes and sockets have no file path on macOS.
            return
    elif isinstance(value, (str, bytes)):
        path = os.fsdecode(value)
        if isinstance(directory, int) and directory >= 0 and not os.path.isabs(path):
            path = os.path.join(_descriptor_path(directory), path)
    else:
        return
    resolved = _resolved(path)
    if not (resolved + "/").startswith(_live):
        return
    frame = sys._getframe(2)
    while frame.f_back and frame.f_globals.get("__name__", "") in (__name__, "pathlib", "pathlib._local", "pathlib._abc", "io"):
        frame = frame.f_back
    detail = f"Unsafe message write {path} ({resolved}), caller {frame.f_code.co_filename}:{frame.f_lineno}"
    _failures.append(detail)
    raise AssertionError(detail)


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "open":
        flags = args[2]
        if isinstance(flags, int) and flags & _WRITE:
            _check(args[0], _open_directory.get())
    elif event in _DIRECTORY_ARGUMENT:
        index = _DIRECTORY_ARGUMENT[event]
        _check(args[0], args[index] if index >= 0 else -1)
    elif event in ("os.rename", "os.link"):
        _check(args[0], args[2])
        _check(args[1], args[3])
    elif event == "os.symlink":
        _check(args[1], args[2])


def check_failures() -> None:
    """Report a refused write even if the code under test caught the exception."""
    if _failures:
        detail = _failures[0]
        _failures.clear()
        raise AssertionError(detail)


@contextmanager
def protect_fixture(path: str) -> Generator[None]:
    """Exercise the live guard on an additional temporary folder."""
    global _live
    original = _live
    _live += (os.path.realpath(path) + "/",)
    try:
        yield
    finally:
        _live = original
        check_failures()


def install() -> None:
    global _live
    if _live:
        return
    state = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/state")
    roots = [os.path.join(state, "message"), os.path.join(state, "adhoc_review/.pause-holds")]
    if extra := os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"):
        roots.append(extra)
    _live = tuple(os.path.realpath(root) + "/" for root in roots)
    sys.addaudithook(_audit)
    if os.open in os.supports_dir_fd:
        os.open = _open_at
        os.supports_dir_fd.add(_open_at)
