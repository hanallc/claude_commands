"""Protect the account's live message files in Python tests and their children."""
from __future__ import annotations

import os
import pwd
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib.machinery import ModuleSpec, PathFinder
from types import ModuleType

_MAC = os.uname().sysname == "Darwin"
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC | os.O_CREAT
_DIRECTORY_ARGUMENT = {"os.mkdir": 2, "os.remove": 1, "os.rmdir": 1, "os.chmod": 2,
                       "os.chown": 3, "os.utime": 3, "os.truncate": -1}
_live: tuple[str, ...] = ()
_failures: list[str] = []
_REPORT = "DEVTOOLS_TEST_MESSAGE_REPORT"
_LIVE_STATE = "DEVTOOLS_TEST_LIVE_STATE"
_configured_state = ""
_report = os.environ.get(_REPORT, "")
_owner = 0
_read_offset = 0
_entry_only = ContextVar("entry_only", default=False)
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


def share_report() -> None:
    """Give descendants one private report for this test process."""
    global _owner, _report
    if not _report:
        import atexit
        import tempfile

        descriptor, _report = tempfile.mkstemp(prefix="message-refusals-")
        _close(descriptor)
        _owner = os.getpid()

        def remove_report() -> None:
            if _owner == os.getpid():
                try:
                    os.unlink(_report)
                except FileNotFoundError:
                    pass

        atexit.register(remove_report)
    os.environ[_REPORT] = _report


def _record(detail: str) -> None:
    _failures.append(detail)
    if _report and _owner != os.getpid():
        descriptor = _open(_report, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            _ = os.write(descriptor, os.fsencode(detail + "\n"))
        finally:
            _close(descriptor)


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


def _check(value: object, directory: object = -1, *, entry: bool = False) -> None:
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
    if entry:
        parent, name = os.path.split(path.rstrip(os.sep) or os.sep)
        resolved = os.path.normpath(os.path.join(_resolved(parent or "."), name))
    else:
        resolved = _resolved(path)
    if not (resolved + "/").startswith(_live):
        return
    frame = sys._getframe(2)
    while frame.f_back and frame.f_globals.get("__name__", "") in (__name__, "pathlib", "pathlib._local", "pathlib._abc", "io"):
        frame = frame.f_back
    detail = f"Unsafe message write {path} ({resolved}), caller {frame.f_code.co_filename}:{frame.f_lineno}"
    _record(detail)
    raise AssertionError(detail)


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "open":
        flags = args[2]
        if isinstance(flags, int) and flags & _WRITE:
            _check(args[0], _open_directory.get())
    elif event in _DIRECTORY_ARGUMENT:
        index = _DIRECTORY_ARGUMENT[event]
        _check(args[0], args[index] if index >= 0 else -1, entry=event in ("os.remove", "os.rmdir", "os.mkdir")
               or (event == "os.utime" and _entry_only.get()))
    elif event in ("os.setxattr", "os.removexattr"):
        _check(args[0], entry=_entry_only.get())
    elif event in ("os.rename", "os.link"):
        _check(args[0], args[2], entry=event == "os.rename" or _entry_only.get())
        _check(args[1], args[3], entry=True)
    elif event == "os.symlink":
        _check(args[1], args[2], entry=True)
    elif event == "socket.bind":
        address = args[1]
        if isinstance(address, (str, bytes)) and address and not os.fsdecode(address).startswith("\0"):
            _check(address, entry=True)
    elif event == "sqlite3.connect":
        database = args[0]
        if isinstance(database, (str, bytes, os.PathLike)):
            from typing import cast

            path = os.fsdecode(cast(str | bytes | os.PathLike[str] | os.PathLike[bytes], database))
            if path.startswith("file:"):
                from urllib.parse import unquote, urlsplit

                _check(unquote(urlsplit(path).path))
            if path and path != ":memory:":
                _check(path)


def check_failures() -> None:
    """Report a refused write even if the code under test caught the exception."""
    global _read_offset
    if _owner == os.getpid() and os.path.getsize(_report) > _read_offset:
        with open(_report, "rb") as report:
            _ = report.seek(_read_offset)
            _failures.append(os.fsdecode(report.read()).rstrip())
            _read_offset = report.tell()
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


def _guard_creates() -> None:
    # Python emits no audit events for mkfifo and mknod.
    fifo = os.mkfifo

    def mkfifo(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], mode: int = 0o666,
               *, dir_fd: int | None = None) -> None:
        _check(os.fspath(path), dir_fd, entry=True)
        fifo(path, mode, dir_fd=dir_fd)

    os.mkfifo = mkfifo
    if fifo in os.supports_dir_fd:
        os.supports_dir_fd.add(mkfifo)
    if hasattr(os, "mknod"):
        node = os.mknod

        def mknod(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], mode: int = 0o600, device: int = 0,
                  *, dir_fd: int | None = None) -> None:
            _check(os.fspath(path), dir_fd, entry=True)
            node(path, mode, device, dir_fd=dir_fd)

        os.mknod = mknod
        if node in os.supports_dir_fd:
            os.supports_dir_fd.add(mknod)


def _guard_link_options() -> None:
    # The audit events omit follow_symlinks.
    def wrap(operation: Callable[..., None]) -> None:
        @wraps(operation)
        def guarded(*args: object, **options: object) -> None:
            token = _entry_only.set(not options.get("follow_symlinks", True))
            try:
                operation(*args, **options)
            finally:
                _entry_only.reset(token)

        setattr(os, operation.__name__, guarded)
        for supported in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if operation in supported:
                supported.add(guarded)

    wrap(os.link)
    wrap(os.utime)
    if hasattr(os, "setxattr"):
        wrap(os.setxattr)
        wrap(os.removexattr)


class _SubprocessBoundary:
    """Keep subprocess and its dependencies out of commands that start no children."""

    def find_spec(self, name: str, path: Sequence[str] | None, target: ModuleType | None = None, /) -> ModuleSpec | None:
        if name != "subprocess":
            return None
        spec = PathFinder.find_spec(name, path, target)
        loader = spec.loader if spec is not None else None
        if loader is not None:
            load = loader.exec_module

            def exec_module(module: ModuleType) -> None:
                sys.meta_path.remove(self)
                load(module)
                _guard_test_children()

            vars(loader)["exec_module"] = exec_module
        return spec


def _guard_test_children() -> None:
    # A test can replace the environment and keep only its run folder.
    import subprocess
    from typing import cast

    initialize = cast(Callable[..., None], subprocess.Popen.__init__)
    directory = os.path.dirname(os.path.realpath(__file__))
    alias = os.path.join(os.path.dirname(directory), "session_python_startup")
    hook = alias if os.path.isdir(alias) else directory

    @wraps(initialize)
    def launch(self: object, *args: object, **options: object) -> None:
        position = len(args)
        if len(args) > 1:
            from inspect import signature

            position = tuple(signature(initialize).parameters).index("env") - 1
        positional = len(args) > position
        supplied = args[position] if positional else options.get("env")
        environment = os.environ if supplied is None else cast(Mapping[str, str], supplied)
        marked = environment.get("DEVTOOLS_TEST_MESSAGE_GUARD")
        inherited = environment.get("PYTHONPATH", "")
        if (marked or environment.get("DEVTOOLS_TEST_RUN_FOLDER")) and (
                not marked or not inherited or _LIVE_STATE not in environment):
            child = dict(environment, DEVTOOLS_TEST_MESSAGE_GUARD="1")
            _ = child.setdefault(_LIVE_STATE, _configured_state)
            if _report and (not marked or not inherited):
                child[_REPORT] = _report
            if not marked or not inherited:
                child["PYTHONPATH"] = hook + (os.pathsep + inherited if inherited else "")
            if positional:
                args = (*args[:position], child, *args[position + 1:])
            else:
                options["env"] = child
        initialize(self, *args, **options)

    setattr(subprocess.Popen, "__init__", launch)


def install() -> None:
    global _live, _configured_state
    if _live:
        return
    state = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/state")
    roots = [os.path.join(state, "message"), os.path.join(state, "adhoc_review/.pause-holds")]
    configured = os.environ.get(_LIVE_STATE, os.environ.get("XDG_STATE_HOME", ""))
    if configured:
        configured = os.path.realpath(configured)
        roots.append(os.path.join(configured, "message"))
    _configured_state = configured
    os.environ[_LIVE_STATE] = configured
    if extra := os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"):
        roots.append(extra)
    _live = tuple(os.path.realpath(root) + "/" for root in roots)
    sys.addaudithook(_audit)
    _guard_creates()
    _guard_link_options()
    if "subprocess" in sys.modules:
        _guard_test_children()
    else:
        sys.meta_path.insert(0, _SubprocessBoundary())
    if os.open in os.supports_dir_fd:
        os.open = _open_at
        os.supports_dir_fd.add(_open_at)
