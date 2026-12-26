"""Protect the account's live message files in Python tests and their children."""
from __future__ import annotations

import os
from enum import Enum, auto
import pwd
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from importlib.machinery import ModuleSpec, PathFinder
from types import ModuleType

TYPE_CHECKING = False

if TYPE_CHECKING or __package__:
    from .message_paths import MessagePaths


def _paths_type() -> type[MessagePaths]:
    if __package__:
        return MessagePaths

    # An isolated command has no package search path.
    from importlib.machinery import SourceFileLoader

    module = ModuleType("_guard_paths")
    SourceFileLoader(module.__name__, os.path.join(os.path.dirname(__file__), "message_paths.py")).exec_module(module)
    return module.MessagePaths  # pyright: ignore[reportAny]  # the loader gives an untyped module


_MAC = os.uname().sysname == "Darwin"
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC | os.O_CREAT
_DIRECTORY_ARGUMENT = {"os.mkdir": 2, "os.remove": 1, "os.rmdir": 1, "os.chmod": 2,
                       "os.chown": 3, "os.utime": 3, "os.truncate": -1}
_WRITE_EVENTS = frozenset((*_DIRECTORY_ARGUMENT, "os.setxattr", "os.removexattr", "os.rename", "os.link", "os.symlink"))
_live: tuple[str, ...] = ()
_failures: list[str] = []
_REPORT = "DEVTOOLS_TEST_MESSAGE_REPORT"
_LIVE_STATE = "DEVTOOLS_TEST_LIVE_STATE"
_LIVE_PAUSE = "DEVTOOLS_TEST_LIVE_PAUSE"
# The session root of the configuration. A test can select a private root, so sitecustomize.py sets this name first.
_LIVE_SESSIONS = "DEVTOOLS_TEST_LIVE_SESSIONS"
_live_sessions = ""
# The configured folder of the account notes. sitecustomize.py sets this name too.
_LIVE_NOTES = "DEVTOOLS_TEST_LIVE_NOTES"
_live_notes = ""
# The saved work names of one version of a recorder state file.
_saved_names: dict[tuple[str, int, int, int], tuple[str, ...]] = {}
_configured_pause = ""
_configured_state = ""
_report = os.environ.get(_REPORT, "")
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
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return (0, 0)
    return info.st_dev, info.st_ino


def _new_report(directory: str | None) -> str:
    import tempfile

    try:
        descriptor, path = tempfile.mkstemp(prefix="message-refusals-", dir=directory)
        _close(descriptor)
        return os.path.abspath(path)
    except OSError:
        return ""


def share_report() -> None:
    """Start a direct test journal or reuse the inherited runner journal."""
    global _report, _identity
    if not _report:
        import atexit

        _report = _new_report(None)
        if not _report:
            return
        owner = os.getpid()
        path = _report

        def remove_report() -> None:
            if owner == os.getpid():
                with suppress(OSError):
                    os.unlink(path)

        _ = atexit.register(remove_report)
    if _identity == (0, 0):
        _identity = _file_identity(_report)
    os.environ[_REPORT] = _report


@contextmanager
def private_report(directory: str | None = None) -> Generator[str]:
    """Give a runner or a refusal regression a distinct journal."""
    global _report, _identity, _failures
    previous = _report, _identity, _failures
    inherited = os.environ.get(_REPORT)
    path = _new_report(directory)
    owner = os.getpid()
    _report, _identity, _failures = path, _file_identity(path), []
    os.environ[_REPORT] = path
    try:
        yield path
    finally:
        _report, _identity, _failures = previous
        if inherited is None:
            _ = os.environ.pop(_REPORT, None)
        else:
            os.environ[_REPORT] = inherited
        if path and os.getpid() == owner:
            with suppress(OSError):
                os.unlink(path)


def _record(detail: str) -> None:
    _failures.append(detail)
    if not _report:
        return
    if _identity == (0, 0):
        share_report()
    with suppress(OSError):
        descriptor = _open(_report, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) == _identity:
                _ = os.write(descriptor, os.fsencode(detail + "\n"))
        finally:
            _close(descriptor)


def _descriptor_path(descriptor: int) -> str:
    if _MAC:
        import fcntl

        return os.fsdecode(fcntl.fcntl(descriptor, 50, bytes(1024)).partition(b"\0")[0])
    return f"/proc/self/fd/{descriptor}"


def write_path_answers(guard: object, arguments: tuple[object, ...]) -> dict[str, str]:
    """Share the resolved paths of one write between two guards.

    Python gives each audit hook of one write the same argument tuple. The first guard starts the answers.
    The second guard takes them, and they end there. The live config guard copies this source into its startup hook.
    """
    held_answers: dict[str, tuple[tuple[object, ...], object, dict[str, str]]] = sys.__dict__
    held = held_answers.pop("_devtools_write_path_answers", None)
    if held is not None and held[0] is arguments and held[1] is not guard:
        return held[2]
    answers: dict[str, str] = {}
    # The held tuple stays alive, so no later write can have its identity.
    held_answers["_devtools_write_path_answers"] = (arguments, guard, answers)
    return answers


def end_write_path_answers() -> None:
    """End the answers of a refused write, which no second guard sees."""
    held_answers: dict[str, object] = sys.__dict__
    _ = held_answers.pop("_devtools_write_path_answers", None)


def _resolved(path: str, answers: dict[str, str]) -> str:
    if (resolved := answers.get(path)) is None:
        resolved = _kernel_path(path)
        # The current folder is not in a relative path, so each guard resolves that path itself.
        if path.startswith("/"):
            answers[path] = resolved
    return resolved


def _kernel_path(path: str) -> str:
    # The kernel resolves existing paths without the test's replacement file functions.
    if _path_flag:
        if path.startswith("/proc/self/fd/") and path[len("/proc/self/fd/"):].isdecimal():
            try:
                target = _readlink(path)
                if target.startswith("/") and not target.endswith(" (deleted)"):
                    return target
            except (OSError, ValueError):
                pass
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


def _work_names(run: str) -> tuple[str, ...]:
    """Give the phase folder names that the recorder saved for a run. A state that this code cannot read gives none."""
    import json

    try:
        descriptor = _open(run + "/progress_history_state.json", os.O_RDONLY | os.O_CLOEXEC)
        try:
            info = os.fstat(descriptor)
            version = run, info.st_mtime_ns, info.st_size, info.st_ino
            if (names := _saved_names.get(version)) is None:
                state: dict[str, dict[str, str] | None] = json.loads(  # pyright: ignore[reportAny]
                    os.read(descriptor, info.st_size))
                names = _saved_names[version] = tuple((state.get("work_names") or {}).values())
            return names
        finally:
            _close(descriptor)
    except (OSError, ValueError, AttributeError):
        return ()


def _in_live_run(path: str) -> bool:
    """Tell if a path is in the run folder of a session, outside the run's temporary folder, or in a phase folder.

    A session has the run folder `unit` or the run folders `run/<id>` (scripts/lib/session_folder.py).
    The phase folders of a `unit` run are beside it. Other tools make temporary folders there too,
    so only a name that the recorder saved shows a phase folder.
    The tests of a unit keep their files in the `tmp` folder of its run.
    """
    if not _live_sessions or not path.startswith(_live_sessions + "/"):
        return False
    parts = path[len(_live_sessions) + 1:].split("/")
    if len(parts) > 1 and parts[1] not in ("unit", "run"):
        folder = "/".join(parts[1:]) + "/"
        return any(folder.startswith(f"{name}/") for name in _work_names(f"{_live_sessions}/{parts[0]}/unit"))
    run_parts = {"unit": 2, "run": 3}.get(parts[1], 0) if len(parts) > 1 else 0
    return bool(run_parts) and parts[run_parts:run_parts + 1] != ["tmp"]


def _check(value: object, directory: object, answers: dict[str, str], *, entry: bool = False) -> None:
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
        resolved = os.path.normpath(os.path.join(_resolved(parent or ".", answers), name))
    else:
        resolved = _resolved(path, answers)
    if not (resolved + "/").startswith(_live) and not _in_live_run(resolved):
        return
    frame = sys._getframe(2)  # pyright: ignore[reportPrivateUsage]  # documented CPython API
    while frame.f_back and frame.f_globals.get("__name__", "") in (__name__, "pathlib", "pathlib._local", "pathlib._abc", "io"):
        frame = frame.f_back
    detail = f"Unsafe message write {path} ({resolved}), caller {frame.f_code.co_filename}:{frame.f_lineno}"
    _record(detail)
    raise AssertionError(detail)


def _check_link(value: object, directory: object, answers: dict[str, str]) -> None:
    mode = _link_mode.get()
    if mode is not PathSemantics.FollowTarget:
        _check(value, directory, answers, entry=True)
    if mode is not PathSemantics.EntryOnly:
        _check(value, directory, answers)


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "open":
        flags = args[2]
        if isinstance(flags, int) and flags & _WRITE:
            _check_write(event, args)
    elif event in _WRITE_EVENTS:
        _check_write(event, args)
    elif event == "socket.bind":
        address = args[1]
        if isinstance(address, (str, bytes)) and address and not os.fsdecode(address).startswith("\0"):
            _check(address, -1, {}, entry=True)
    elif event == "sqlite3.connect":
        database = args[0]
        if isinstance(database, (str, bytes, os.PathLike)):
            path = os.fsdecode(database)
            if path.startswith("file:"):
                from urllib.parse import unquote, urlsplit

                _check(unquote(urlsplit(path).path), -1, {})
            if path and path != ":memory:":
                _check(path, -1, {})


def _check_write(event: str, args: tuple[object, ...]) -> None:
    answers = write_path_answers(_audit, args)
    try:
        if event == "open":
            _check(args[0], _open_directory.get(), answers)
        elif event in _DIRECTORY_ARGUMENT:
            index = _DIRECTORY_ARGUMENT[event]
            directory = args[index] if index >= 0 else -1
            if event in ("os.utime", "os.chown", "os.chmod"):
                _check_link(args[0], directory, answers)
            else:
                _check(args[0], directory, answers, entry=event != "os.truncate")
        elif event in ("os.setxattr", "os.removexattr"):
            _check_link(args[0], -1, answers)
        elif event in ("os.rename", "os.link"):
            if event == "os.rename":
                _check(args[0], args[2], answers, entry=True)
            else:
                _check_link(args[0], args[2], answers)
            _check(args[1], args[3], answers, entry=True)
        elif event == "os.symlink":
            _check(args[1], args[2], answers, entry=True)
    except BaseException:
        end_write_path_answers()
        raise


def check_failures() -> None:
    """Report a refused write even if the code under test caught the exception."""
    if _failures:
        raise AssertionError(_failures[0])
    if _report and _identity != (0, 0) and _file_identity(_report) == _identity:
        with suppress(OSError), open(_report, "rb") as report:
            if line := report.readline():
                raise AssertionError(os.fsdecode(line).rstrip())


@contextmanager
def protect_fixture(*paths: str) -> Generator[None]:
    """Put the live guard on additional folders."""
    global _live
    original = _live
    _live += tuple(os.path.realpath(path) + "/" for path in paths)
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
        _check(os.fspath(path), dir_fd, {}, entry=True)
        fifo(path, mode, dir_fd=dir_fd)

    os.mkfifo = mkfifo
    if fifo in os.supports_dir_fd:
        os.supports_dir_fd.add(mkfifo)
    if hasattr(os, "mknod"):
        node = os.mknod

        def mknod(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], mode: int = 0o600, device: int = 0,
                  *, dir_fd: int | None = None) -> None:
            _check(os.fspath(path), dir_fd, {}, entry=True)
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
def _start_guard(path, paths, journal, identity):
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
        entry(paths, journal, identity)
    except Exception as error:
        raise SystemExit(f"Test guard startup failed: {error}") from error
"""


def _adopt(paths: tuple[tuple[str, ...], str, str, str], journal: str, identity: tuple[int, int]) -> None:
    global _configured_state, _configured_pause, _live_sessions, _live_notes, _live, _report, _identity
    roots, _configured_state, _configured_pause, sessions = paths
    # The roots have the notes folder too.
    _live_notes = os.environ.get(_LIVE_NOTES, "")
    # A test of this guard can name a private folder as the live session root of its child.
    _live_sessions = os.environ.get(_LIVE_SESSIONS) or sessions
    _report, _identity = journal, identity
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        if extra := os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"):
            roots = (*roots, os.path.realpath(extra) + "/")
    if _startup is Startup.Pending:
        _activate(roots)
    else:
        _live = tuple(dict.fromkeys((*roots, *_live)))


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
        run_module_as_main: Callable[[str], object] = vars(runpy)["_run_module_as_main"]  # pyright: ignore[reportAny]
        _ = run_module_as_main(target)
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
        if state is None or bool(environment.get(_LIVE_SESSIONS)) != bool(_live_sessions) or not set(_live).issubset(_roots(
                state, environment.get(_LIVE_PAUSE, ""), environment.get(_LIVE_NOTES, ""),
                environment.get("DEVTOOLS_TEST_MESSAGE_ROOT"))):
            return False
        return True
    except OSError:
        return False


def _python_command(command: object, executable: object, environment: Mapping[str, str]) -> object:
    from typing import cast

    if isinstance(command, (str, bytes, os.PathLike)):
        words = [os.fsdecode(command)]
    else:
        arguments = cast(Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]], command)
        words = [os.fsdecode(word) for word in arguments]
        command = words
    if not words:
        return command
    binary = os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else words[0]
    name = os.path.basename(binary)
    if not (name.startswith("python") and name[6:].strip("0123456789.") == ""):
        return command
    index = 1
    mode, target = "stdin", ""
    flags: list[str] = []
    while index < len(words):
        word = words[index]
        if word in ("-V", "--version", "-h", "--help", "--help-all", "--help-env", "--help-xoptions"):
            return command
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
                return command
            if mode == "command" and target.removeprefix("# devtools guarded script\n").startswith(_BOOTSTRAP):
                return command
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
    if all(flag in ("-P", "-B", "-u") for flag in flags) and _native_startup(environment):
        return command
    context = (_guard_path, (_live, _configured_state, _configured_pause, _live_sessions), _report, _identity)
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
    return [words[0], *flags, "-c", code, *tail]


_inside_popen = ContextVar("inside_popen", default=False)


def _guard_replacements() -> None:
    def wrap(operation: Callable[..., object]) -> None:
        @wraps(operation)
        def launch(path: object, argv: object, *args: object, **kwargs: object) -> object:
            from typing import cast

            if _inside_popen.get() and operation.__name__ in ("posix_spawn", "posix_spawnp"):
                return operation(path, argv, *args, **kwargs)
            supplied = args[0] if args else kwargs.get("env")
            environment = os.environ if supplied is None else cast(Mapping[str, str], supplied)
            return operation(path, _python_command(argv, path, environment), *args, **kwargs)

        setattr(os, operation.__name__, launch)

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
        if not shell:
            executable = args[2] if len(args) > 2 else options.get("executable")
            original = args[0] if args else options.get("args")
            guarded = _python_command(original, executable, environment)
            if guarded is not original:
                if args:
                    args = (guarded, *args[1:])
                else:
                    options["args"] = guarded
        marked = environment.get("DEVTOOLS_TEST_MESSAGE_GUARD")
        inherited = environment.get("PYTHONPATH", "")
        test_folder = os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD") and environment.get("DEVTOOLS_TEST_RUN_FOLDER")
        if (marked or test_folder) and (
                not marked or not inherited or not {_LIVE_STATE, _LIVE_PAUSE, _LIVE_SESSIONS, _LIVE_NOTES} <= environment.keys()):
            child = dict(environment, DEVTOOLS_TEST_MESSAGE_GUARD="1")
            _ = child.setdefault(_LIVE_STATE, _configured_state)
            _ = child.setdefault(_LIVE_PAUSE, _configured_pause)
            _ = child.setdefault(_LIVE_SESSIONS, _live_sessions)
            _ = child.setdefault(_LIVE_NOTES, _live_notes)
            if _report and (not marked or not inherited):
                child[_REPORT] = _report
            if not marked or not inherited:
                child["PYTHONPATH"] = hook + (os.pathsep + inherited if inherited else "")
            if positional:
                args = (*args[:position], child, *args[position + 1:])
            else:
                options["env"] = child
        token = _inside_popen.set(True)
        try:
            initialize(self, *args, **options)
        finally:
            _inside_popen.reset(token)

    setattr(subprocess.Popen, "__init__", launch)


class Startup(Enum):
    Pending = auto()
    TestReady = auto()


_startup = Startup.Pending


def install() -> None:
    global _configured_state, _configured_pause, _live_sessions, _live_notes, _live
    _live_sessions = os.environ.get(_LIVE_SESSIONS, _live_sessions)
    _live_notes = os.environ.get(_LIVE_NOTES, _live_notes)
    if _startup is Startup.TestReady and _LIVE_STATE in os.environ and _LIVE_PAUSE in os.environ:
        return
    paths = _paths_type()(os.path.expanduser("~"), os.environ.get("XDG_STATE_HOME", ""))
    _configured_state = os.environ.setdefault(_LIVE_STATE, os.path.realpath(os.path.dirname(paths.state)))
    _configured_pause = os.environ.setdefault(_LIVE_PAUSE, os.path.realpath(paths.pause_holds))
    roots = _roots(_configured_state, _configured_pause, _live_notes, os.environ.get("DEVTOOLS_TEST_MESSAGE_ROOT"))
    if _startup is Startup.TestReady:
        _live = tuple(dict.fromkeys((*_live, *roots)))
        return
    _activate(roots)


def _roots(configured: str, pause: str, notes: str, extra: str | None) -> tuple[str, ...]:
    account = _paths_type()(pwd.getpwuid(os.getuid()).pw_dir, "")
    roots = [account.state, account.pause_holds]
    if configured:
        roots.append(os.path.join(configured, "message"))
    if pause:
        roots.append(pause)
    if notes:
        roots.append(notes)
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
    if __name__ in sys.modules:
        sys.modules["_devtools_active_guard"] = sys.modules[__name__]
    sys.__dict__["_devtools_guard_entry"] = _adopt
    sys.__dict__["_devtools_guard_target"] = _run_target
    _startup = Startup.TestReady
