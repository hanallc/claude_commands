"""Protect the account's live message files in Python tests and their children."""
from __future__ import annotations

import atexit
import fcntl
import mmap
import os
from enum import Enum, auto
import pwd
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib.machinery import ModuleSpec, PathFinder
from types import ModuleType

TYPE_CHECKING = False

if TYPE_CHECKING:
    from .message_paths import MessagePaths


def _paths_type() -> type[MessagePaths]:
    if __package__:
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            from .message_paths import MessagePaths

            return MessagePaths
        finally:
            sys.dont_write_bytecode = previous

    # An isolated command has no package search path.
    from importlib.machinery import SourceFileLoader

    module = ModuleType("_guard_paths")
    SourceFileLoader(module.__name__, os.path.join(os.path.dirname(__file__), "message_paths.py")).exec_module(module)
    return module.MessagePaths


_MAC = os.uname().sysname == "Darwin"
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC | os.O_CREAT
_DIRECTORY_ARGUMENT = {"os.mkdir": 2, "os.remove": 1, "os.rmdir": 1, "os.chmod": 2,
                       "os.chown": 3, "os.utime": 3, "os.truncate": -1}
_live: tuple[str, ...] = ()
_failures: list[str] = []
_REPORT = "DEVTOOLS_TEST_MESSAGE_REPORT"
_LIVE_STATE = "DEVTOOLS_TEST_LIVE_STATE"
_LIVE_PAUSE = "DEVTOOLS_TEST_LIVE_PAUSE"
_configured_pause = ""
_configured_state = ""
_TICKET = "DEVTOOLS_TEST_MESSAGE_TICKET"
_HEADER = b"0message-guard-v1\n"
_failure_flag: mmap.mmap
_report = os.environ.get(_REPORT, "")
_owner = 0
_ticket = ""
_READY_FD = "DEVTOOLS_TEST_MESSAGE_READY_FD"
_descriptor = -1
_write = os.write
_fstat = os.fstat
_identity: tuple[int, int] = (0, 0)
_guard_path = os.path.realpath(__file__)


class PathSemantics(Enum):
    EntryOnly = auto()
    FollowTarget = auto()
    Unknown = auto()


_link_mode = ContextVar("link_mode", default=PathSemantics.Unknown)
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


def _file_identity(path: str) -> tuple[int, int]:
    info = os.stat(path, follow_symlinks=False)
    return info.st_dev, info.st_ino


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _new_report(directory: str | None) -> str:
    import tempfile

    descriptor, path = tempfile.mkstemp(prefix="message-refusals-", dir=directory)
    try:
        if _write(descriptor, _HEADER) != len(_HEADER):
            raise AssertionError("Incomplete guard ledger header")
    finally:
        _close(descriptor)
    return os.path.abspath(path)


def _connect() -> int:
    global _failure_flag
    descriptor = _open(_report, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    try:
        info = _fstat(descriptor)
        if (info.st_dev, info.st_ino) != _identity or os.pread(descriptor, len(_HEADER), 0) != _HEADER:
            raise AssertionError("Invalid guard ledger")
        _failure_flag = mmap.mmap(descriptor, 1, access=mmap.ACCESS_WRITE)
        if _owner != os.getpid():
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        _close(descriptor)
        raise
    return descriptor


def _append(line: str) -> None:
    info = _fstat(_descriptor)
    if (info.st_dev, info.st_ino) != _identity:
        raise AssertionError("The guard ledger changed")
    data = os.fsencode(line.replace("\n", " ") + "\n")
    if _write(_descriptor, data) != len(data):
        raise AssertionError("Incomplete guard record")


def _register(label: str) -> str:
    ticket = os.urandom(16).hex()
    frame = sys._getframe(1)
    while frame.f_back and frame.f_globals.get("__name__") in (__name__, "subprocess"):
        frame = frame.f_back
    _append(f"+{ticket} {label} {os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}")
    return ticket


def _ready() -> None:
    # The runner completes each ready record after the last child releases its shared lock.
    global _ticket
    if _ticket:
        _append("=" + _ticket)
        _ticket = ""
        if channel := os.environ.pop(_READY_FD, ""):
            descriptor = int(channel)
            try:
                if _write(descriptor, b"1") != 1:
                    raise AssertionError("Incomplete guard startup signal")
            finally:
                _close(descriptor)


def share_report() -> None:
    """Only the runner can create a ledger. A child must adopt its launch ticket."""
    global _report, _identity, _descriptor, _owner
    if not _report:
        if _ticket or os.environ.get(_TICKET):
            raise AssertionError("Missing child guard ledger")
        _report = _new_report(None)
        _owner = os.getpid()
        path = _report
        owner = _owner

        def remove_report() -> None:
            if owner == os.getpid():
                _remove(path)

        atexit.register(remove_report)
    if _descriptor < 0:
        if _identity == (0, 0):
            _identity = _file_identity(_report)
        _descriptor = _connect()
    os.environ[_REPORT] = _report


@contextmanager
def private_report(directory: str | None = None) -> Generator[str]:
    """Give the runner or a refusal regression a separate ledger."""
    global _report, _identity, _failures, _descriptor, _owner, _ticket, _failure_flag
    previous = _report, _identity, _failures, _descriptor, _owner, _ticket
    previous_flag = _failure_flag if _descriptor >= 0 else None
    inherited = os.environ.get(_REPORT)
    path = _new_report(directory)
    owner = os.getpid()
    _report, _identity, _failures, _owner, _ticket = path, _file_identity(path), [], owner, ""
    _descriptor = _connect()
    os.environ[_REPORT] = path
    try:
        yield path
    finally:
        _close(_descriptor)
        _failure_flag.close()
        _report, _identity, _failures, _descriptor, _owner, _ticket = previous
        if previous_flag is not None:
            _failure_flag = previous_flag
        if inherited is None:
            _ = os.environ.pop(_REPORT, None)
        else:
            os.environ[_REPORT] = inherited
        if os.getpid() == owner:
            _remove(path)


def _record(detail: str) -> None:
    _failures.append(detail)
    _failure_flag[0] = ord("1")
    _append("!" + detail)


def _descriptor_path(descriptor: int) -> str:
    if _MAC:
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


def _check_link(value: object, directory: object = -1) -> None:
    mode = _link_mode.get()
    if mode is not PathSemantics.FollowTarget:
        _check(value, directory, entry=True)
    if mode is not PathSemantics.EntryOnly:
        _check(value, directory)


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "open":
        flags = args[2]
        if isinstance(flags, int) and flags & _WRITE:
            _check(args[0], _open_directory.get())
    elif event in _DIRECTORY_ARGUMENT:
        index = _DIRECTORY_ARGUMENT[event]
        directory = args[index] if index >= 0 else -1
        if event in ("os.utime", "os.chown", "os.chmod"):
            _check_link(args[0], directory)
        else:
            _check(args[0], directory, entry=event != "os.truncate")
    elif event in ("os.setxattr", "os.removexattr"):
        _check_link(args[0])
    elif event in ("os.rename", "os.link"):
        if event == "os.rename":
            _check(args[0], args[2], entry=True)
        else:
            _check_link(args[0], args[2])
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


def check_failures(*, final: bool = True) -> None:
    """Only the owner checks for missing completion records after cleanup."""
    if _failures:
        raise AssertionError(_failures[0])
    if not _report or _file_identity(_report) != _identity:
        raise AssertionError("The guard ledger changed")
    pending: dict[bytes, bytes] = {}
    ready: set[bytes] = set()
    with open(_report, "rb") as report:
        closing = final and _owner == os.getpid()
        if closing:
            try:
                fcntl.flock(report.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise AssertionError("Incomplete guard records: a child is active") from error
        header = report.readline()
        if header[1:] != _HEADER[1:]:
            raise AssertionError("Invalid guard ledger")
        for line in report:
            if line.startswith(b"!"):
                raise AssertionError(os.fsdecode(line[1:]).rstrip())
            ticket, separator, label = line[1:-1].partition(b" ")
            if len(ticket) != 32 or not line.endswith(b"\n") or ticket.strip(b"0123456789abcdef"):
                raise AssertionError("Invalid guard record")
            if line.startswith(b"+") and separator and ticket not in pending:
                pending[ticket] = label
            elif line.startswith(b"=") and not separator and ticket in pending and ticket not in ready:
                ready.add(ticket)
            elif line.startswith(b"-") and not separator and ticket in pending:
                del pending[ticket]
                ready.discard(ticket)
            else:
                raise AssertionError(f"Unexpected guard record {line[:34]!r}")
        if header != _HEADER or _failure_flag[0] != ord("0"):
            raise AssertionError("Guard reporting failed")
        if closing:
            for ticket in ready:
                _append("-" + ticket.decode("ascii"))
                del pending[ticket]
            if pending:
                raise AssertionError(f"Incomplete guard records: {len(pending)} {list(pending.values())[:3]}")


@contextmanager
def protect_fixture(path: str) -> Generator[None]:
    """Exercise the live guard on an additional temporary folder."""
    global _live
    original = _live
    _live += (os.path.realpath(path) + "/",)
    with private_report():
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
            entry = operation.__name__ in ("lchown", "lchmod") or not options.get("follow_symlinks", True)
            token = _link_mode.set(PathSemantics.EntryOnly if entry else PathSemantics.FollowTarget)
            try:
                operation(*args, **options)
            finally:
                _link_mode.reset(token)

        setattr(os, operation.__name__, guarded)
        for supported in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if operation in supported:
                supported.add(guarded)

    wrap(os.link)
    wrap(os.utime)
    wrap(os.chown)
    wrap(os.chmod)
    if hasattr(os, "lchown"):
        wrap(os.lchown)
    if hasattr(os, "lchmod"):
        wrap(os.lchmod)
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


# The interpreter runs this target even when it ignores site hooks and the environment.
_BOOTSTRAP = """# devtools guarded child
def _start_guard(path, roots, journal, identity, ticket, state, pause):
    import sys
    try:
        entry = vars(sys).get("_devtools_guard_entry")
        if entry is None:
            from importlib.util import module_from_spec, spec_from_file_location
            spec = spec_from_file_location("_devtools_child_guard", path)
            module = module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            entry = module._adopt
        entry(roots, journal, identity, ticket, state, pause)
    except Exception as error:
        raise SystemExit(f"Test guard startup failed: {error}") from error
"""


def _adopt(roots: tuple[str, ...], journal: str, identity: tuple[int, int], ticket: str,
           state: str, pause: str) -> None:
    global _live, _report, _identity, _ticket, _descriptor, _configured_state, _configured_pause
    if _file_identity(journal) != identity:
        raise AssertionError("The test refusal report changed")
    if _descriptor >= 0 and _identity != identity:
        _close(_descriptor)
        _descriptor = -1
    _report, _identity, _ticket = journal, identity, ticket
    _configured_state, _configured_pause = state, pause
    if _descriptor < 0:
        _descriptor = _connect()
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        if extra := os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"):
            roots = (*roots, os.path.realpath(extra) + "/")
    if _startup is Startup.Pending:
        _activate(roots)
    else:
        _live = tuple(dict.fromkeys((*roots, *_live)))
        _ready()


def _run_target(mode: str, target: str, options: list[str]) -> None:
    # Restore native arguments and the script search folder before the target imports anything.
    namespace = vars(sys.modules["__main__"])
    namespace.pop("_start_guard", None)
    namespace.pop("_run_target", None)
    if mode in ("file", "stdin") and target and sys.argv[0] == "-c":
        del sys.argv[0]
    if mode == "command" and not options[-1]:
        options[-1] = target
    sys.orig_argv[:] = [sys.orig_argv[0], *options, *sys.argv[1:]]
    if mode == "module":
        import runpy

        if not sys.flags.safe_path:
            sys.path[0] = os.getcwd()
        runpy._run_module_as_main(target)
        return
    if mode == "file":
        filename = os.path.abspath(target)
        if not sys.flags.safe_path:
            sys.path[0] = os.path.dirname(os.path.realpath(filename))
        namespace["__file__"] = filename
        namespace["__cached__"] = None
        with open(filename, "rb") as source:
            code = compile(source.read(), filename, "exec", dont_inherit=True)
    elif mode == "stdin":
        namespace["__file__"] = "<stdin>"
        code = compile(sys.stdin.read(), "<stdin>", "exec", dont_inherit=True)
    else:
        code = compile(target, "<string>", "exec", dont_inherit=True)
    exec(code, namespace)


def _native_startup(environment: Mapping[str, str]) -> bool:
    # Gate ownership checks read the script name from the operating system.
    # Keep that name only when startup installs the same guard and report.
    if not environment.get("DEVTOOLS_TEST_MESSAGE_GUARD") or environment.get(_REPORT) != _report:
        return False
    startup = environment.get("PYTHONPATH", "").split(os.pathsep, 1)[0]
    if not os.path.isabs(startup) or not os.path.isfile(os.path.join(startup, "sitecustomize.py")):
        return False
    directory = os.path.dirname(_guard_path)
    try:
        if os.path.realpath(startup) != directory:
            # A numbered copy can supply the same hook from another checkout.
            for name in ("sitecustomize.py", "message_guard_test_support.py"):
                with open(os.path.join(startup, name), "rb") as candidate:
                    with open(os.path.join(directory, name), "rb") as source:
                        if candidate.read() != source.read():
                            return False
        state = environment.get(_LIVE_STATE)
        if state is None or not set(_live).issubset(_roots(
                state, environment.get(_LIVE_PAUSE, ""), environment.get("DEVTOOLS_TEST_MESSAGE_ROOT"))):
            return False
        return _file_identity(_report) == _identity
    except OSError:
        return False


class LaunchRequest:
    def __init__(self, command: object, environment: Mapping[str, str], ticket: str = "") -> None:
        self.command: object = command
        self.environment: Mapping[str, str] = environment
        self.ticket: str = ticket


def _python_command(command: object, executable: object, environment: Mapping[str, str], *, inherit: bool = False) -> LaunchRequest:
    from typing import cast

    if isinstance(command, (str, bytes, os.PathLike)):
        words = [os.fsdecode(command)]
    else:
        arguments = cast(Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]], command)
        words = [os.fsdecode(word) for word in arguments]
        command = words
    request = LaunchRequest(command, environment)
    if not words:
        return request
    binary = os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else words[0]
    name = os.path.basename(binary)
    shim = name == "py" and binary.endswith("scripts/lib/py")
    if shim and words[1:2] != ["--cache-folder"] and environment.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        return _native_request(request, "shim")
    if not (name.startswith("python") and name[6:].strip("0123456789.") == ""):
        return request
    index = 1
    mode, target = "stdin", ""
    flags: list[str] = []
    while index < len(words):
        word = words[index]
        if word in ("-V", "--version", "-h", "--help", "--help-all", "--help-env", "--help-xoptions"):
            return request
        if word == "--":
            index += 1
            if index < len(words):
                mode, target = "file", words[index]
                index += 1
            break
        if word == "-" or not word.startswith("-"):
            mode, target = ("stdin", "-") if word == "-" else ("file", word)
            index += 1
            break
        if word.startswith(("-c", "-m")):
            mode = "command" if word[1] == "c" else "module"
            index += 1
            if len(word) > 2:
                target = word[2:]
            elif index < len(words):
                target = words[index]
                index += 1
            else:
                return request
            break
        if word in ("-W", "-X", "--check-hash-based-pycs"):
            flags.extend(words[index:index + 2])
            index += 2
            continue
        if not word.startswith(("-W", "-X", "--")) and ("c" in word or "m" in word):
            detail = f"Unsupported Python test launch option {word}"
            _record(detail)
            raise AssertionError(detail)
        flags.append(word)
        index += 1
    if _identity == (0, 0):
        share_report()
    if (not inherit or mode == "file") and all(flag in ("-P", "-B", "-u") for flag in flags) and _native_startup(environment):
        return _native_request(request, name)
    ticket = _register(name + " " + mode)
    context = (_guard_path, _live, _report, _identity, ticket, _configured_state, _configured_pause)
    original = words[1:index]
    if mode == "command" and original[-1] == target:
        original[-1] = ""
    # The CPU report reads the script name from the next argument.
    label = "# devtools guarded script\n" if mode == "file" else ""
    code = (label + _BOOTSTRAP + f"_start_guard{context!r}\n"
            + f"__import__('sys')._devtools_guard_target({mode!r}, {target!r}, {original!r})")
    tail = words[index:]
    if mode in ("file", "stdin") and target:
        tail.insert(0, target)
    return LaunchRequest([words[0], *flags, "-c", code, *tail], environment, ticket)


def _native_request(request: LaunchRequest, label: str) -> LaunchRequest:
    ticket = _register(label)
    child = dict(request.environment)
    child[_REPORT] = _report
    child[_TICKET] = f"{_identity[0]}:{_identity[1]}:{ticket}"
    child[_LIVE_STATE] = _configured_state
    child[_LIVE_PAUSE] = _configured_pause
    return LaunchRequest(request.command, child, ticket)


_inside_popen = ContextVar("inside_popen", default=False)


def _cancel_launch(request: LaunchRequest) -> None:
    # No child exists when the operating system refuses the launch.
    if request.ticket:
        _append("-" + request.ticket)


def _guard_replacements() -> None:
    def wrap(operation: Callable[..., object]) -> None:
        @wraps(operation)
        def launch(executable: object, arguments: object, *args: object, **kwargs: object) -> object:
            from typing import cast

            replacing = operation.__name__ in ("execv", "execve")
            if not replacing and _inside_popen.get():
                return operation(executable, arguments, *args, **kwargs)
            supplied = args[0] if args else kwargs.get("env")
            environment = os.environ if supplied is None else cast(Mapping[str, str], supplied)
            request = _python_command(arguments, executable, environment, inherit=operation.__name__ == "execv")
            try:
                if request.environment is not environment:
                    if operation.__name__ == "execv":
                        return execute(executable, request.command, request.environment)
                    if args:
                        args = (request.environment, *args[1:])
                    else:
                        kwargs["env"] = request.environment
                return operation(executable, request.command, *args, **kwargs)
            except BaseException:
                _cancel_launch(request)
                raise

        setattr(os, operation.__name__, launch)

    execute: Callable[..., object] = os.execve
    wrap(os.execv)
    wrap(os.execve)
    if hasattr(os, "posix_spawn"):
        wrap(os.posix_spawn)
        wrap(os.posix_spawnp)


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
        shell = args[8] if len(args) > 8 else options.get("shell")
        original = args[0] if args else options.get("args")
        executable = args[2] if len(args) > 2 else options.get("executable")
        request = LaunchRequest(original, environment) if shell else _python_command(original, executable, environment)
        if request.command is not original:
            if args:
                args = (request.command, *args[1:])
            else:
                options["args"] = request.command
        marked = environment.get("DEVTOOLS_TEST_MESSAGE_GUARD")
        inherited = environment.get("PYTHONPATH", "")
        test_folder = os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD") and environment.get("DEVTOOLS_TEST_RUN_FOLDER")
        child = request.environment
        if marked or test_folder:
            child = dict(child, DEVTOOLS_TEST_MESSAGE_GUARD="1")
            child[_REPORT] = _report
            child[_LIVE_STATE] = _configured_state
            child[_LIVE_PAUSE] = _configured_pause
            if not marked or not inherited:
                child["PYTHONPATH"] = hook + (os.pathsep + inherited if inherited else "")
        reader = writer = -1
        token = _inside_popen.set(True)
        try:
            if request.ticket:
                # A caller can stop the child as soon as Popen returns.
                reader, writer = os.pipe()
                child = dict(child, **{_READY_FD: str(writer)})
                close_fds = args[7] if len(args) > 7 else options.get("close_fds", True)
                supplied_fds = args[16] if len(args) > 16 else options.get("pass_fds", ())
                if close_fds or supplied_fds:
                    descriptors = (*cast(Sequence[int], supplied_fds), writer)
                    if len(args) > 16:
                        args = (*args[:16], descriptors)
                    else:
                        options["pass_fds"] = descriptors
                else:
                    os.set_inheritable(writer, True)
            if child is not environment:
                if positional:
                    args = (*args[:position], child, *args[position + 1:])
                else:
                    options["env"] = child
            initialize(self, *args, **options)
        except BaseException:
            if reader >= 0:
                _close(reader)
            _cancel_launch(request)
            raise
        finally:
            _inside_popen.reset(token)
            if writer >= 0:
                _close(writer)
        if reader >= 0:
            try:
                # EOF leaves the ticket incomplete. Preserve the child's diagnostic.
                _ = os.read(reader, 1)
            finally:
                _close(reader)

    setattr(subprocess.Popen, "__init__", launch)


class Startup(Enum):
    Pending = auto()
    TestReady = auto()


_startup = Startup.Pending


def install() -> None:
    global _configured_state, _configured_pause, _live, _ticket, _identity
    if launch := os.environ.pop(_TICKET, ""):
        device, inode, _ticket = launch.split(":")
        _identity = int(device), int(inode)
    if _startup is Startup.TestReady and _LIVE_STATE in os.environ and _LIVE_PAUSE in os.environ:
        return
    paths = _paths_type()(os.path.expanduser("~"), os.environ.get("XDG_STATE_HOME", ""))
    _configured_state = os.environ.setdefault(_LIVE_STATE, os.path.realpath(os.path.dirname(paths.state)))
    _configured_pause = os.environ.setdefault(_LIVE_PAUSE, os.path.realpath(paths.pause_holds))
    roots = _roots(_configured_state, _configured_pause, os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"))
    if _startup is Startup.TestReady:
        _live = tuple(dict.fromkeys((*_live, *roots)))
        return
    _activate(roots)


def _roots(configured: str, pause: str, extra: str | None) -> tuple[str, ...]:
    account = _paths_type()(pwd.getpwuid(os.getuid()).pw_dir, "")
    roots = [account.state, account.pause_holds]
    if configured:
        roots.append(os.path.join(configured, "message"))
    if pause:
        roots.append(pause)
    if extra:
        roots.append(extra)
    return tuple(os.path.realpath(root) + "/" for root in roots)


def _activate(roots: tuple[str, ...]) -> None:
    global _live, _startup
    _live = roots
    _guard_replacements()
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
    if _descriptor < 0:
        share_report()
    if __name__ in sys.modules:
        sys.modules["_devtools_active_guard"] = sys.modules[__name__]
    vars(sys)["_devtools_guard_entry"] = _adopt
    vars(sys)["_devtools_guard_target"] = _run_target
    _ready()
    _startup = Startup.TestReady
