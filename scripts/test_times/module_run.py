#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Run unittest discovery and record each test's time."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import time

_STARTED_AT = time.perf_counter()
startup_cpu_s = 0.0
__unittest = True

import gc

if __name__ == "__main__":
    # Runner startup objects live until the process ends, so a collection over them is wasted work.
    gc.disable()

import ctypes
import json
import os
import fcntl
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum, EnumType, StrEnum
from functools import wraps
from hashlib import file_digest, sha256
from inspect import currentframe, getsource, signature
from pathlib import Path
import re
import resource
import select
import signal
import stat
import struct
import subprocess
import sys
import tempfile
from types import FrameType, MethodType, TracebackType
from typing import TYPE_CHECKING, ClassVar, Final, Literal, NamedTuple, Protocol, TypedDict, cast, final, override
import unittest
import unittest.case as unittest_case

from scripts.lib.python_startup.sitecustomize import UnverifiedGateParent, checkout_root, gate_parent, measure_python_child

if TYPE_CHECKING:
    from scripts.lib import conf
    from scripts.lib.testing_folders import PreparedTestRunsParent
    from scripts.test_times.gate_record import TestStatus


def program_key(argv: Sequence[str | bytes]) -> str:
    program = os.path.basename(os.fsdecode(argv[0]))
    python = program.startswith(("python", "pypy"))
    if not python and program not in ("bash", "sh"):
        return program
    if python and len(argv) > 5 and argv[3] == "-c" and argv[4] == guardian_code:
        return f"{program} {os.fsdecode(argv[5])}"
    args = iter(argv)
    _ = next(args)
    for raw in args:
        arg = os.fsdecode(raw)
        if arg == "--":
            return f"{program} {os.fsdecode(next(args, ''))}".rstrip()
        if not arg.startswith("-") or arg == "-":
            return f"{program} {arg}"
        if arg.startswith("--"):
            continue
        if arg.endswith("c"):
            return f"{program} -c" if python else program
        if python and arg.endswith("m"):
            return f"{program} -m {os.fsdecode(next(args, ''))}".rstrip()
        if arg.endswith(("W", "X") if python else ("o", "O")):
            _ = next(args, "")
    return program


module_starts: dict[str, int] = {}
active_starts = module_starts
child_log: Path | None = None
child_programs: dict[int, str] = {}
current_test = ""
launch_tests: dict[int, str] = {}
reaped: list[dict[str, object]] = []

# The isolated guardian skips sitecustomize. Keep its flags and restore its script arguments.
guardian_code = """
import os, sys, resource, atexit, json
sys.argv.pop(0)
log = os.environ.pop("L643_CHILD_LOG")
test = os.environ.pop("L643_TEST")
def record():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    try:
        row = dict(pid=os.getpid(), ppid=os.getppid(), test=test, program=sys.argv[0],
                   fork=False, cpu_s=usage.ru_utime + usage.ru_stime, startup_cpu_s=0.0)
        with open(log, "a") as stream:
            stream.write(json.dumps(row) + chr(10))
    except OSError:
        pass
atexit.register(record)
__file__ = sys.argv[0]
with open(__file__, "rb") as source:
    code = compile(source.read(), __file__, "exec")
exec(code)
"""


def measured_wait(pid: int, options: int, /) -> tuple[int, int]:
    actual, status, usage = os.wait4(pid, options)
    if actual > 0 and (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
        reaped.append(dict(pid=actual, test=launch_tests.get(actual, current_test),
                           program=child_programs.get(actual, "untracked"),
                           cpu_s=usage.ru_utime + usage.ru_stime))
    return actual, status


def child_measures() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    if child_log is None:
        return rows
    try:
        with child_log.open("rb") as lines:
            for line in lines:
                try:
                    row = cast(dict[str, object], json.loads(line))
                    row["launch"] = child_programs.get(cast(int, row["pid"]), "")
                    rows.append(row)
                except Exception:
                    continue
    except OSError:
        pass
    return rows


def count_start(event: str, arguments: tuple[object, ...]) -> None:
    if event not in ("subprocess.Popen", "os.fork"):
        return
    try:
        key = "os.fork" if event == "os.fork" else program_key(cast(Sequence[str | bytes], arguments[1]))
        counts = active_starts
        counts[key] = counts.get(key, 0) + 1
    except Exception:
        # A hook error would prevent the process from starting.
        return


ExceptionInfo = tuple[type[BaseException], BaseException, TracebackType] | tuple[None, None, None]

_OUTCOME_PRIORITY: dict[TestStatus, int] = {
    "pass": 0, "skip": 1, "expected_failure": 2,
    "unexpected_success": 3, "fail": 4, "error": 5,
}


@dataclass(frozen=True)
class OpenTest:
    test_id: str


@dataclass(frozen=True)
class NoOpenTest:
    """No parent test runs during fixture outcomes."""


@dataclass(frozen=True)
class NoConfigReadLog:
    """The isolated project has no config reader to record its reads."""


class UnknownModuleInput(Enum):
    UNKNOWN = "unknown module input"


class NoLiveConfig(Enum):
    MISSING = "no live config file"


class _ModuleHostKindType(EnumType):
    def __getattr__(cls, name: str) -> ModuleHostKind:
        """Resolve the configured Linux workstation alias to the local host kind."""
        member = cls.__members__.get(name)
        if isinstance(member, ModuleHostKind):
            return member
        if name.isupper() and not name.startswith("_"):
            from scripts.lib import conf

            try:
                settings = conf.read_or_repository("machines")
                for alias in settings.words("aliases"):
                    if name == alias.upper() and settings.text(f"{alias}.platform") == "linux":
                        return ModuleHostKind.LOCAL
            except conf.Unusable:
                pass
        raise AttributeError(name)


class ModuleHostKind(StrEnum, metaclass=_ModuleHostKindType):
    LOCAL = "linux-workstation"
    MAC_LINUX = "mac-linux"
    AWS = "aws"


class ModuleToolVersions(NamedTuple):
    python: str
    git: str
    basedpyright: str
    node: str
    chromium: str


class LauncherIdentity(NamedTuple):
    path: str
    digest: str
    invocation: str = ""

    def complete(self) -> bool:
        return bool(self.path) and re.fullmatch(r"[0-9a-f]{64}", self.digest) is not None


class ControllerInputs(NamedTuple):
    source_digest: str
    guest_digest: str

    def complete(self) -> bool:
        return all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in self)


@dataclass(frozen=True)
class ModuleToolProfile:
    host: ModuleHostKind
    versions: ModuleToolVersions
    nix_profile: tuple[str, ...] = ()
    python_launcher: LauncherIdentity | None = None
    python_interpreter: LauncherIdentity | None = None
    controller: ControllerInputs | None = None

    def complete(self) -> bool:
        return (all(version.strip() for version in self.versions)
                and self.python_launcher is not None and self.python_launcher.complete()
                and self.python_interpreter is not None and self.python_interpreter.complete()
                and (self.controller is None if self.host is not ModuleHostKind.AWS
                     else self.controller is not None and self.controller.complete())
                and _known_nix_profile(self.host, self.nix_profile))


def _known_nix_profile(host: ModuleHostKind, paths: tuple[str, ...]) -> bool:
    if host is not ModuleHostKind.AWS:
        return not paths
    return (len(paths) >= 2 and re.fullmatch(r"/nix/store/[^/\s]+", paths[0]) is not None
            and all(re.fullmatch(r"/nix/store/[^/\s]+(?:/bin)?", path) for path in paths[1:]))


class ObservedLauncher(NamedTuple):
    invoked: Path
    resolved: Path
    stamp: conf.ConfigurationStamp
    identity: LauncherIdentity

    def unchanged(self) -> bool:
        from scripts.lib import conf

        return self.invoked.resolve(strict=True) == self.resolved and conf.file_stamp(self.resolved) == self.stamp


def _observe_launcher(invoked: Path, *, repository: Path | None = None) -> ObservedLauncher | None:
    from scripts.lib import conf

    if not invoked.is_file() or not os.access(invoked, os.X_OK):
        return None
    resolved = invoked.resolve(strict=True)
    with resolved.open("rb") as stream:
        stamp = conf.ConfigurationStamp.from_stat(os.fstat(stream.fileno()))
        digest = file_digest(stream, "sha256").hexdigest()
    path, invocation = str(resolved), str(invoked)
    if repository is not None:
        prefix = str(repository) + "/"
        path, invocation = path.removeprefix(prefix), invocation.removeprefix(prefix)
    return ObservedLauncher(invoked, resolved, stamp, LauncherIdentity(path, digest, "" if invocation == path else invocation))


def read_module_tool_profile(repo: Path, host: ModuleHostKind, *, nix_profile: tuple[str, ...] = (),
                             controller: ControllerInputs | None = None
                             ) -> ModuleToolProfile | UnknownModuleInput:
    """Read the versions once on the machine that runs the modules."""
    from scripts.lib.process_failure import failure_detail

    overrides = {"CLAUDE_PYTHON", "GATE_PYTHON", "PYTHONHOME", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__",
                 "VIRTUAL_ENV", "CONDA_PREFIX"}
    if (overrides.intersection(os.environ) or not _known_nix_profile(host, nix_profile)
            or (host is ModuleHostKind.AWS and (controller is None or not controller.complete()))):
        return UnknownModuleInput.UNKNOWN
    commands = ("git", os.environ.get("GATE_BASEDPYRIGHT", "basedpyright"), "node", "google-chrome")
    try:
        root = repo.resolve()
        python = root / "scripts/lib/py"
        launcher = _observe_launcher(python, repository=root)
        if launcher is None:
            return UnknownModuleInput.UNKNOWN
        program = "import sys; print(sys.executable); print('Python', sys.version.split()[0])"
        probe = subprocess.run([str(python), "-I", "-c", program],
                               cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False)
        if probe.returncode:
            print(f"{python}: {failure_detail(probe)}", file=sys.stderr)
            return UnknownModuleInput.UNKNOWN
        parts = probe.stdout.splitlines()
        if len(parts) != 2 or not Path(parts[0]).is_absolute() or not parts[1].strip():
            return UnknownModuleInput.UNKNOWN
        interpreter = _observe_launcher(Path(parts[0]))
        if interpreter is None:
            return UnknownModuleInput.UNKNOWN
        versions = [parts[1]]
        for command in commands:
            probe = subprocess.run([command, "--version"], cwd=repo, stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=5, check=False)
            if probe.returncode:
                print(f"{command} --version: {failure_detail(probe)}", file=sys.stderr)
                return UnknownModuleInput.UNKNOWN
            version = probe.stdout.strip()
            if not version:
                version = probe.stderr.strip()
            if not version:
                return UnknownModuleInput.UNKNOWN
            versions.append(version)
        if not launcher.unchanged() or not interpreter.unchanged():
            return UnknownModuleInput.UNKNOWN
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return UnknownModuleInput.UNKNOWN
    return ModuleToolProfile(host, ModuleToolVersions(*versions), nix_profile, launcher.identity,
                             interpreter.identity, controller)


def live_config_hash(source: Path, digests: dict[Path, tuple[conf.ConfigurationStamp, str | UnknownModuleInput]]
                     ) -> str | NoLiveConfig | UnknownModuleInput:
    """Hash the same live file bytes that conf reads."""
    from scripts.lib import conf

    try:
        info = source.stat()
    except FileNotFoundError:
        return NoLiveConfig.MISSING
    except OSError:
        return UnknownModuleInput.UNKNOWN
    if not stat.S_ISREG(info.st_mode):
        return UnknownModuleInput.UNKNOWN
    stamp = conf.ConfigurationStamp.from_stat(info)
    previous = digests.get(source)
    if previous is not None and previous[0] == stamp:
        return previous[1]
    try:
        contents = conf.read_bytes(source)
        if contents.stamp != stamp or conf.file_stamp(source) != stamp:
            return UnknownModuleInput.UNKNOWN
        has_override = conf.may_have_host_override(contents.data.decode("utf-8"))
    except (OSError, ValueError):
        return UnknownModuleInput.UNKNOWN
    digest = UnknownModuleInput.UNKNOWN if has_override else sha256(contents.data).hexdigest()
    digests[source] = (stamp, digest)
    return digest


@final
class RepositoryReadAudit:
    """Record repository listings and file reads in this process."""

    def __init__(self, root: Path, folders: set[str], contents: set[str]) -> None:
        self.roots = tuple(dict.fromkeys((os.path.realpath(root), os.path.abspath(root))))
        self.folders = folders
        self.contents = contents
        self.process_id = os.getpid()
        self.current_process = os.getpid
        self.decode = os.fsdecode
        self.current_directory = os.getcwd
        self.normalize = os.path.normpath
        self.read_link = os.readlink
        self.get_descriptor_path = fcntl.fcntl
        self.descriptor_path_command = cast(int, getattr(fcntl, "F_GETPATH", 50))
        self.platform = sys.platform
        self.current_frame = currentframe
        self.file_status = os.stat
        self.is_regular = stat.S_ISREG
        self.write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC | os.O_EXCL

    def absolute_path(self, path: str, cwd: str) -> str:
        return self.normalize(path if path.startswith("/") else cwd + "/" + path)

    def listed_folder(self, value: object, cwd: str) -> set[str]:
        if value is None:
            value = cwd
        if isinstance(value, int):
            try:
                if self.platform == "darwin":
                    value = self.get_descriptor_path(value, self.descriptor_path_command, bytes(1024)).split(b"\0", 1)[0]
                else:
                    value = self.read_link(f"/proc/self/fd/{value}")
            except (OSError, ValueError):
                return {"/"}
        if not isinstance(value, (str, bytes, os.PathLike)):
            return set()
        absolute = self.absolute_path(self.decode(value), cwd)
        for root in self.roots:
            if absolute == root:
                return {"."}
            if absolute.startswith(root + "/"):
                return {absolute[len(root) + 1:]}
        return set()

    def git_folders(self, arguments: tuple[object, ...]) -> set[str]:
        command = arguments[1]
        if not isinstance(command, (list, tuple)):
            return set()
        values = cast(Sequence[object], command)
        if not values or not all(isinstance(value, (str, bytes, os.PathLike)) for value in values):
            return set()
        argv = [self.decode(cast(str | bytes | os.PathLike[str] | os.PathLike[bytes], value)) for value in values]
        if argv[0].rsplit("/", 1)[-1] != "git":
            return set()
        current_directory = self.current_directory()
        cwd = current_directory if arguments[2] is None else self.decode(
            cast(str | bytes | os.PathLike[str] | os.PathLike[bytes], arguments[2]))
        cwd = self.absolute_path(cwd, current_directory)
        index = 1
        while index < len(argv):
            option = argv[index]
            if option == "-C" and index + 1 < len(argv):
                cwd = self.absolute_path(argv[index + 1], cwd)
                index += 2
            elif option.startswith("-C"):
                cwd = self.absolute_path(option[2:], cwd)
                index += 1
            elif option in {"-c", "--git-dir", "--work-tree", "--namespace"}:
                index += 2
            elif option.startswith("-"):
                index += 1
            else:
                break
        if index == len(argv) or argv[index] != "ls-files" or not self.listed_folder(cwd, current_directory):
            return set()
        pathspecs: list[str] = []
        index += 1
        while index < len(argv):
            option = argv[index]
            if option == "--":
                pathspecs.extend(argv[index + 1:])
                break
            if option in {"-x", "--exclude", "-X", "--exclude-from", "--exclude-per-directory", "--format"}:
                index += 2
                continue
            if not option.startswith("-"):
                pathspecs.append(option)
            index += 1
        if not pathspecs:
            return {"/"}
        folders: set[str] = set()
        for pathspec in pathspecs:
            # Complex Git pathspecs conservatively cover the repository.
            if pathspec.startswith(":") or any(mark in pathspec for mark in ("*", "?", "[")):
                folders.add("/")
                continue
            for folder in self.listed_folder(pathspec, cwd):
                folders.add("/" if folder == "." else folder.rstrip("/") + "/")
        return folders

    def __call__(self, event: str, arguments: tuple[object, ...]) -> None:
        if event not in {"os.scandir", "os.listdir", "subprocess.Popen", "open"}:
            return
        if self.current_process() != self.process_id:
            return
        try:
            target = self.folders
            if event == "open":
                mode, flags = arguments[1:3]
                if (not isinstance(flags, int) or flags & self.write_flags
                        or isinstance(mode, str) and (not mode.startswith("r") or "+" in mode)):
                    return
                paths = self.listed_folder(arguments[0], self.current_directory())
                paths = {path for path in paths if path not in {".", "/"}
                         and not path.startswith("config/") and "__pycache__" not in path.split("/")}
                if not paths:
                    return
                # Use the original spelling for the existing-file check.
                if not self.is_regular(self.file_status(cast(str | bytes | os.PathLike[str] | os.PathLike[bytes] | int,
                                                            arguments[0])).st_mode):
                    return
                target = self.contents
            else:
                paths = (self.git_folders(arguments) if event == "subprocess.Popen"
                         else self.listed_folder(arguments[0], self.current_directory()))
            if not paths:
                return
            frame: FrameType | None = self.current_frame()
            try:
                while frame is not None:
                    if frame.f_code.co_filename == "<frozen importlib._bootstrap_external>":
                        return
                    frame = frame.f_back
            finally:
                del frame
            target.update(paths)
        except (OSError, ValueError):
            # Observation cannot change a test's result.
            return


# Used reads (List 780).
# Record the repository files and folders that a test module uses, with its child processes.
#
# The record has three sources:
# 1. An audit hook in the test process and in each Python child. It logs file reads, imports, folder
#    listings and the files that a started command names. A read inside a copy function is a copy, not a use.
# 2. An inotify watch on the module temporary folder, in the runner supervisor. It sees the file reads of
#    every child, a shell or a compiled program too, in the copies that the tests make.
# 3. The supervisor maps each path to a repository path and writes the list as `used_reads` in the
#    module times. A path in a copy maps to the longest repository path that ends the same way.
#
# A record that can be incomplete (a full event queue or a watch that cannot be added) is not written,
# so the module has no record and a selection keeps it.
#
# The record costs about 14% of the test CPU, so only a module run with RECORD_USED_READS=1 records.
# The AWS merge gate sets it until the first green merge gate of the day (the producer, List 643, Dec 1).

USED_READS_LOG: Final = "USED_READS_LOG"
RECORD_USED_READS: Final = "RECORD_USED_READS"
# A run that computes module keys also records config bytes.
RECORD_MODULE_INPUTS: Final = "RECORD_MODULE_INPUTS"
TIMES_KEY: Final = "used_reads"

IN_MOVED_TO: Final = 0x00000080
IN_CLOSE_NOWRITE: Final = 0x00000010
IN_CREATE: Final = 0x00000100
IN_Q_OVERFLOW: Final = 0x00004000
IN_ISDIR: Final = 0x40000000
IN_NONBLOCK: Final = os.O_NONBLOCK
IN_CLOEXEC: Final = os.O_CLOEXEC
WATCH_MASK: Final = IN_CLOSE_NOWRITE | IN_CREATE | IN_MOVED_TO
EVENT_HEADER: Final = struct.Struct("iIII")


def install_used_read_log(roots: tuple[str, ...], log: str) -> None:
    """Log each repository or temporary path that this process reads, imports, lists or starts.

    The function holds its own imports, because the Python child startup file holds a copy of its source.
    """
    import os
    import stat
    import sys

    # Tests mock these functions, so the hook keeps the real ones from install time.
    open_file, write_file, descriptor_status = os.open, os.write, os.fstat
    read_link, current_directory = os.readlink, os.getcwd
    file_status, is_regular, decode = os.stat, stat.S_ISREG, os.fsdecode
    normalize, join = os.path.normpath, os.path.join
    prefixes = tuple(root.rstrip("/") + "/" for root in roots)
    config_inputs = bool(os.environ.get("CONF_INPUT_SCOPE") and os.environ.get("CONF_READ_LOG"))
    written: set[str] = set()
    state = {"descriptor": -1, "device": -1, "inode": -1}
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC | os.O_EXCL
    copy_names = frozenset({"copy_file", "copy_with_bytecode", "copy_config_file_fixture"})

    def under_roots(path: str) -> bool:
        return path.startswith(prefixes) or path in roots

    def emit(kind: str, path: str) -> None:
        if "\n" in path or "\r" in path:
            kind, path = "unknown", "unsupported pathname"
        entry = f"{kind}\t{path}"
        if entry in written:
            return
        written.add(entry)
        # A child can close the kept descriptor and get its number for another file, such as a lock.
        # So the hook writes only when the number still names its log, and opens the log again if not.
        # It opens the log once in most processes, because each open runs the other audit hooks.
        try:
            status = descriptor_status(state["descriptor"]) if state["descriptor"] >= 0 else None
        except OSError:
            status = None
        if status is None or (status.st_dev, status.st_ino) != (state["device"], state["inode"]):
            state["descriptor"] = open_file(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
            status = descriptor_status(state["descriptor"])
            state["device"], state["inode"] = status.st_dev, status.st_ino
        _ = write_file(state["descriptor"], (entry + "\n").encode("utf-8", "surrogateescape"))

    def is_file(path: str) -> bool:
        try:
            return is_regular(file_status(path).st_mode)
        except OSError:
            return False

    def absolute(value: object, cwd: str) -> str:
        if isinstance(value, int):
            return read_link(f"/proc/self/fd/{value}")
        if isinstance(value, (str, bytes, os.PathLike)):
            text = decode(value)
            return normalize(text if text.startswith("/") else join(cwd, text))
        return ""

    def frames() -> tuple[bool, bool]:
        """Tell whether a copy function or the import system makes this call."""
        # inspect and typing cost each Python child startup time, so the hook imports neither.
        frame = sys._getframe()  # pyright: ignore[reportPrivateUsage]  # documented CPython API; inspect.currentframe wraps it
        copy = imports = False
        try:
            while frame is not None:
                code = frame.f_code
                if code.co_filename.endswith("/shutil.py") or code.co_name in copy_names:
                    copy = True
                elif code.co_filename == "<frozen importlib._bootstrap_external>":
                    imports = True
                frame = frame.f_back
        finally:
            del frame
        return copy, imports

    def in_config_reader() -> bool:
        frame = sys._getframe(2)  # pyright: ignore[reportPrivateUsage]  # documented CPython API
        try:
            while frame is not None:
                code = frame.f_code
                if ((code.co_name == "_read_config_input" and code.co_filename.endswith("/lib/conf.py"))
                        or (code.co_name == "read_text" and code.co_filename.endswith("/lib/conf_reads.py"))):
                    return True
                frame = frame.f_back
            return False
        finally:
            del frame

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if event not in {"open", "os.scandir", "os.listdir", "subprocess.Popen"}:
            return
        try:
            cwd = current_directory()
            if event == "open":
                mode, flags = arguments[1:3]
                if (not isinstance(flags, int) or flags & write_flags
                        or isinstance(mode, str) and (not mode.startswith("r") or "+" in mode)):
                    return
                path = absolute(arguments[0], cwd)
                if not under_roots(path) or not is_file(path):
                    return
                if (config_inputs and path.endswith(".conf") and "\r" not in path and "\n" not in path
                        and in_config_reader()):
                    return
                copy, _ = frames()
                if not copy:
                    emit("f", path)
            elif event == "subprocess.Popen":
                command = arguments[1]
                values: list[object] = [*command] if isinstance(command, (list, tuple)) else [command]
                directory = absolute(arguments[2], cwd) if arguments[2] is not None else cwd
                for value in values:
                    if not isinstance(value, (str, bytes, os.PathLike)):
                        continue
                    path = absolute(value, directory)
                    if under_roots(path) and is_file(path):
                        emit("f", path)
                if any(decode(value) == "ls-files" for value in values
                       if isinstance(value, (str, bytes, os.PathLike))) and under_roots(directory):
                    # git ls-files lists the whole tree under its folder.
                    emit("r", directory)
            else:
                path = absolute(arguments[0] if arguments[0] is not None else cwd, cwd)
                if not under_roots(path):
                    return
                copy, imports = frames()
                if not copy and not imports:
                    emit("d", path)
        except Exception:
            # An error in a hook stops the audited call, so observation must never raise.
            return

    sys.addaudithook(audit)


def imported_files(roots: tuple[str, ...]) -> list[str]:
    """Name the source file of each loaded module under the roots."""
    prefixes = tuple(root.rstrip("/") + "/" for root in roots)
    files: list[str] = []
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and os.path.normpath(file).startswith(prefixes):
            files.append(os.path.normpath(file))
    return files


def log_imports(roots: tuple[str, ...], log: str) -> None:
    """Add the loaded modules to the log, also those that the runner loaded before the hook."""
    with open(log, "a", encoding="utf-8", errors="surrogateescape") as output:
        for file in imported_files(roots):
            _ = output.write("unknown\tunsupported pathname\n" if "\r" in file or "\n" in file else f"f\t{file}\n")


@final
class NoChildReadWatch:
    """The run records no used reads: it is not a gate module, or the gate gave no times file."""


@final
class ChildReadWatch:
    """Watch a folder tree for the files that any process reads in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.descriptor = cast(int, self.libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC))
        if self.descriptor < 0:
            raise OSError(ctypes.get_errno(), "cannot start the read watch")
        self.folders: dict[int, str] = {}
        self.reads: set[str] = set()
        self.complete = True
        self.add_tree(str(root))

    def add(self, folder: str) -> bool:
        watch = cast(int, self.libc.inotify_add_watch(self.descriptor, os.fsencode(folder), WATCH_MASK))
        if watch < 0:
            # A folder that went away holds no later read; any other failure loses reads.
            if ctypes.get_errno() != 2:
                self.complete = False
            return False
        self.folders[watch] = folder
        return True

    def add_tree(self, folder: str) -> None:
        if not self.add(folder):
            return
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                self.add_tree(entry.path)
            elif entry.is_file(follow_symlinks=False):
                # A file made before its folder had a watch may have been read already.
                self.reads.add(entry.path)

    def drain(self) -> None:
        while True:
            try:
                data = os.read(self.descriptor, 1 << 16)
            except BlockingIOError:
                return
            offset = 0
            while offset < len(data):
                watch, mask, _, length = cast(tuple[int, int, int, int], EVENT_HEADER.unpack_from(data, offset))
                name = data[offset + EVENT_HEADER.size:offset + EVENT_HEADER.size + length].split(b"\0", 1)[0]
                offset += EVENT_HEADER.size + length
                if mask & IN_Q_OVERFLOW:
                    self.complete = False
                    continue
                folder = self.folders.get(watch)
                if folder is None or not name:
                    continue
                path = os.path.join(folder, os.fsdecode(name))
                if mask & IN_ISDIR:
                    if mask & (IN_CREATE | IN_MOVED_TO):
                        self.add_tree(path)
                elif mask & IN_CLOSE_NOWRITE:
                    self.reads.add(path)

    def close(self) -> None:
        os.close(self.descriptor)


def repository_path(path: str, repository: str, temporary: str, *, folder: bool) -> str | None:
    """Map an absolute path to a repository path, or None when no repository entry matches."""
    exists = os.path.isdir if folder else os.path.isfile
    if path == repository:
        return "/"
    in_repository = path.startswith(repository + "/")
    if not in_repository and not path.startswith(temporary + "/"):
        return None
    parts = path[len(repository if in_repository else temporary) + 1:].split("/")
    if not folder and len(parts) >= 2 and parts[-2] == "__pycache__":
        # A compiled file stands for its source file.
        parts = [*parts[:-2], parts[-1].split(".", 1)[0] + ".py"]
    if in_repository:
        relative = "/".join(parts)
    else:
        relative = next(("/".join(parts[start:]) for start in range(len(parts))
                         if exists(os.path.join(repository, *parts[start:]))), "")
        if not relative:
            return None
    first = relative.split("/", 1)[0]
    if first == ".git" or (first == "config" and not in_repository) or not exists(os.path.join(repository, relative)):
        return None
    return relative.rstrip("/") + "/" if folder else relative


def used_paths(entries: Iterable[str], watched: Iterable[str], repository: str, temporary: str) -> list[str]:
    """Join the log and the watch into sorted repository paths.

    A listed folder ends with "/", and a folder listed with its whole tree ends with "/**".
    """
    used: set[str] = set()
    for line in entries:
        kind, _, path = line.partition("\t")
        mapped = repository_path(path, repository, temporary, folder=kind in {"d", "r"})
        if mapped is not None:
            used.add(mapped + "**" if kind == "r" else mapped)
    for path in watched:
        mapped = repository_path(path, repository, temporary, folder=False)
        if mapped is not None:
            used.add(mapped)
    return sorted(used)


def add_used_reads(times: Path, log: Path, watch: ChildReadWatch, repository: Path, config_log: Path | None = None) -> None:
    """Add the record to the module times; leave the times unchanged when the record can be incomplete."""
    temporary = ""
    try:
        watch.drain()
        if not watch.complete or not times.is_file():
            return
        decoded = cast(object, json.loads(times.read_text(encoding="utf-8")))
        if not isinstance(decoded, dict):
            return
        entries = log.read_bytes().decode("utf-8", "surrogateescape").split("\n") if log.is_file() else []
        if (any(line and ("\r" in line or line.partition("\t")[0] not in {"f", "d", "r"}) for line in entries)
                or any("\r" in path or "\n" in path for path in watch.reads)):
            return
        record = cast_record(cast(dict[object, object], decoded))
        if config_log is not None:
            if not config_log.is_file():
                return
            record["config_reads"] = sorted(set(config_log.read_text(encoding="utf-8").splitlines()))
        record[TIMES_KEY] = used_paths(entries, watch.reads, os.path.realpath(repository),
                                       os.path.realpath(watch.root))
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=times.parent,
                                         prefix=f".{times.name}.", delete=False) as handle:
            temporary = handle.name
            json.dump(record, handle)
            _ = handle.write("\n")
        os.replace(temporary, times)
    except (OSError, ValueError) as error:
        print(f"used reads not written: {' '.join(str(error).splitlines())}", file=sys.stderr)
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def cast_record(decoded: dict[object, object]) -> dict[str, object]:
    return {str(key): value for key, value in decoded.items()}


def record_roots(repository: Path, temporary: Path) -> tuple[str, ...]:
    """Give the repository and temporary roots in each spelling that a path can use."""
    return tuple(dict.fromkeys((os.path.realpath(repository), os.path.abspath(repository), os.path.realpath(temporary),
                                os.path.abspath(temporary))))


def start_watch(module_folder: Path, log: Path) -> ChildReadWatch | NoChildReadWatch:
    """Watch the module folder and name the log for the test process and its Python children."""
    if ("TEST_TIMES_OUT" not in os.environ or os.environ.get(RECORD_USED_READS) != "1"
            or not sys.platform.startswith("linux")):
        return NoChildReadWatch()
    try:
        watch = ChildReadWatch(module_folder)
    except OSError as error:
        print(f"used reads not recorded: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return NoChildReadWatch()
    os.environ[USED_READS_LOG] = str(log)
    return watch


def install_live_config_guard(folder: str, violation_log: str, startup_hook: str) -> None:
    """Reject Python writes to the live config and record the first attempt."""
    canonical = os.path.realpath

    def entry_path(path: str) -> str:
        parent, name = os.path.split(path.rstrip(os.sep) or os.sep)
        return os.path.normpath(os.path.join(canonical(parent), name))

    roots = (entry_path(folder), canonical(folder))
    prefixes = tuple(root.rstrip(os.sep) + os.sep for root in roots)
    reported = False
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def descriptor_path(descriptor: int) -> str:
        if sys.platform == "darwin":
            # macOS uses command 50 for F_GETPATH.
            raw = fcntl.fcntl(descriptor, 50, bytes(1024)).split(b"\0", 1)[0]
            return os.fsdecode(raw)
        return os.readlink(f"/proc/self/fd/{descriptor}")

    def check(value: object, directory_fd: object = -1, *, follow_entry: bool) -> None:
        nonlocal reported
        try:
            if isinstance(value, int):
                path = descriptor_path(value)
            elif isinstance(value, (str, bytes)):
                path = os.fsdecode(value)
                if not os.path.isabs(path) and isinstance(directory_fd, int) and directory_fd >= 0:
                    path = os.path.join(descriptor_path(directory_fd), path)
            else:
                return
            absolute = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
            resolved = canonical(absolute) if follow_entry else entry_path(absolute)
        except (OSError, ValueError):
            return
        if resolved in roots or resolved.startswith(prefixes):
            if not os.path.isfile(startup_hook):
                return
            if not reported:
                try:
                    with open(violation_log, "a", encoding="utf-8", errors="backslashreplace") as log:
                        _ = log.write(f"{absolute}\n")
                except FileNotFoundError:
                    if not os.path.isfile(startup_hook):
                        return
                    raise
                reported = True
            raise AssertionError(f"Test attempted to write live configuration at {absolute}")

    def check_entry(value: object, directory_fd: object = -1) -> None:
        check(value, directory_fd, follow_entry=False)

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if event == "open":
            path, _, flags = arguments
            # The event omits dir_fd. The working directory may be wrong.
            if isinstance(flags, int) and flags & write_flags and isinstance(path, (str, bytes)) and os.path.isabs(path):
                exclusive = flags & os.O_CREAT and flags & os.O_EXCL
                check(path, follow_entry=not (flags & os.O_NOFOLLOW or exclusive))
        elif event in {"os.rename", "os.link"}:
            check_entry(arguments[0], arguments[2])
            check_entry(arguments[1], arguments[3])
        elif event == "os.symlink":
            check_entry(arguments[1], arguments[2])
        elif event in {"os.mkdir", "os.remove", "os.rmdir", "shutil.rmtree", "os.chmod", "os.chown", "os.utime"}:
            check_entry(arguments[0], arguments[-1])
        elif event in {"os.setxattr", "os.removexattr"}:
            check_entry(arguments[0])
        elif event == "os.truncate":
            check(arguments[0], follow_entry=True)

    sys.addaudithook(audit)


@contextmanager
def guard_live_config(folder: Path, startup_folder: Path, violation_log: Path) -> Generator[None]:
    """Use the same guard in the runner and its Python child processes."""
    folder = folder.absolute()
    violation_log = violation_log.absolute()
    hook = startup_folder.absolute() / "sitecustomize.py"
    used_log = os.environ.get(USED_READS_LOG, "")
    repository = Path(__file__).absolute().parents[2]
    roots = record_roots(repository, Path(os.environ.get("TMPDIR", "/tmp")))
    used_hook = ("\n" + getsource(install_used_read_log)
                 + f"\ninstall_used_read_log({roots!r}, {used_log!r})\n") if used_log else ""
    _ = hook.write_text(
        """from __future__ import annotations
import fcntl
import os
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec

""" + getsource(measure_python_child)
        + "\nif log := os.environ.get('L643_CHILD_LOG'):\n    measure_python_child(log, sys.argv)\n"
        + getsource(install_live_config_guard)
        + f"\ninstall_live_config_guard({str(folder)!r}, {str(violation_log)!r}, __file__)\n"
        + used_hook
        + """
# Keep the primary hook registered while the next hook runs.
directory = os.path.realpath(os.path.dirname(__file__))
search = iter(sys.path)
for entry in search:
    if os.path.realpath(entry) == directory:
        break
spec = PathFinder.find_spec("sitecustomize", list(search))
if spec is not None and spec.loader is not None:
    module = module_from_spec(spec)
    if __file__ == sys.modules["sitecustomize"].__file__:
        sys.modules["sitecustomize"] = module
    spec.loader.exec_module(module)
""", encoding="utf-8")
    previous = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = (str(hook.parent) if previous is None
                                else os.pathsep.join((str(hook.parent), previous)))
    install_live_config_guard(str(folder), str(violation_log), str(hook))
    try:
        if used_log:
            install_used_read_log(roots, used_log)
        yield
    finally:
        if previous is None:
            _ = os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = previous
        hook.unlink(missing_ok=True)
        if violation_log.exists():
            with violation_log.open(encoding="utf-8") as log:
                raise AssertionError(f"Test attempted to write live configuration at {log.readline().rstrip()}")


@dataclass(frozen=True)
class TimesOutput:
    path: Path
    config_log: Path | NoConfigReadLog


@dataclass(frozen=True)
class NoTimesOutput:
    """The caller did not request a timing file."""


class TestOutput(Protocol):
    """Supply the output methods used by the unittest result."""

    def write(self, text: str, /) -> object: ...

    def flush(self) -> object: ...

    def writeln(self, text: str | None = None, /) -> None: ...


if TYPE_CHECKING:
    # The runtime class does not support the type stub's stream parameter.
    TimedResultBase = unittest.TextTestResult[TestOutput]
else:
    TimedResultBase = unittest.TextTestResult


class TimedResult(TimedResultBase):
    shift_directory: ClassVar[Path | None] = None
    select_shift_log: ClassVar[Callable[[str], str] | None] = None

    def __init__(self, stream: TestOutput, descriptions: bool, verbosity: int,
                 *, durations: int | None = None) -> None:
        super().__init__(stream, descriptions, verbosity, durations=durations)
        self.open_test: OpenTest | NoOpenTest = NoOpenTest()
        self.outcomes: dict[str, TestStatus] = {}
        self.fixtures: set[str] = set()
        self.test_labels: dict[str, str] = {}
        self.cpu_times: dict[str, float] = {}
        self.test_cpu_started: float = 0.0
        self.child_cpu_started: float = 0.0
        self.child_times: dict[str, float] = {}
        self.starts: dict[str, dict[str, int]] = {}
        self.shift_log: Path | None = None
        self.previous_shift_log: str = ""

    @override
    def startTest(self, test: unittest.TestCase) -> None:
        global active_starts
        test_id = test.id()
        global current_test
        current_test = test_id
        active_starts = self.starts[test_id] = {}
        self.test_cpu_started, self.child_cpu_started = cpu_sample()
        self.open_test = OpenTest(test_id)
        self.test_labels[test_id] = test_id.removeprefix(type(test).__module__ + ".")
        super().startTest(test)
        select_log = TimedResult.select_shift_log
        if self.shift_directory is not None and select_log is not None:
            self.shift_log = self.shift_directory / f"shift-{self.testsRun}"
            self.previous_shift_log = select_log(str(self.shift_log))

    @override
    def stopTest(self, test: unittest.TestCase) -> None:
        global active_starts
        total, child = cpu_sample()
        active_starts = module_starts
        global current_test
        current_test = ""
        test_id = test.id()
        self.cpu_times[test_id] = total - self.test_cpu_started
        self.child_times[test_id] = child - self.child_cpu_started
        try:
            super().stopTest(test)
        finally:
            self.open_test = NoOpenTest()
            select_log = TimedResult.select_shift_log
            if self.shift_log is not None and select_log is not None:
                _ = select_log(self.previous_shift_log)
                failed = self.outcomes.get(test.id()) in ("fail", "error", "unexpected_success")
                finish_shift_log(self.shift_log, test.id(), self.stream.writeln, failed=failed)
                self.shift_log = None

    def record_outcome(self, test: unittest.TestCase, status: TestStatus) -> None:
        if isinstance(self.open_test, OpenTest):
            test_id = self.open_test.test_id
        else:
            test_id = test.id()
            self.fixtures.add(test_id)
        previous = self.outcomes.get(test_id, "pass")
        if _OUTCOME_PRIORITY[status] >= _OUTCOME_PRIORITY[previous]:
            self.outcomes[test_id] = status

    @override
    def addSuccess(self, test: unittest.TestCase) -> None:
        self.record_outcome(test, "pass")
        super().addSuccess(test)

    @override
    def addFailure(self, test: unittest.TestCase, err: ExceptionInfo) -> None:
        self.record_outcome(test, "fail")
        super().addFailure(test, err)

    @override
    def addError(self, test: unittest.TestCase, err: ExceptionInfo) -> None:
        self.record_outcome(test, "error")
        super().addError(test, err)

    @override
    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        self.record_outcome(test, "skip")
        super().addSkip(test, reason)

    @override
    def addExpectedFailure(self, test: unittest.TestCase, err: ExceptionInfo) -> None:
        self.record_outcome(test, "expected_failure")
        super().addExpectedFailure(test, err)

    @override
    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        self.record_outcome(test, "unexpected_success")
        super().addUnexpectedSuccess(test)

    @override
    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase,
                   err: ExceptionInfo | None) -> None:
        if err is not None:
            exception_type = err[0]
            status = ("fail" if exception_type is not None
                      and issubclass(exception_type, test.failureException) else "error")
            self.record_outcome(test, status)
        super().addSubTest(test, subtest, err)

    @override
    def addDuration(self, test: unittest.TestCase, elapsed: float) -> None:
        super().addDuration(test, elapsed)
        self.collectedDurations[-1] = (test.id(), elapsed)


def timed_outcomes(result: TimedResult) -> list[tuple[str, TestStatus, float]]:
    """Combine each full test id with its outcome and duration."""
    durations = dict(result.collectedDurations)
    return [(test_id, status, 0.0 if status == "skip" else durations.get(test_id, 0.0))
            for test_id, status in result.outcomes.items()]


def cpu_sample() -> tuple[float, float]:
    """Read own CPU and the CPU of children already reaped by this process."""
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    child = children.ru_utime + children.ru_stime
    return own.ru_utime + own.ru_stime + child, child


class TestMeasure(TypedDict):
    test: str
    s: float
    status: TestStatus
    kind: Literal["test", "fixture"]
    cpu_s: float
    child_cpu_s: float
    starts: dict[str, int]


class FixtureMeasure(TypedDict):
    kind: Literal["fixture"]
    test: str
    s: float
    cpu_s: float


def test_times(result: TimedResult) -> list[TestMeasure]:
    """Keep legacy outcome rows and add the CPU and measure kind."""
    rows: list[TestMeasure] = []
    for test_id, status, elapsed in timed_outcomes(result):
        fixture = test_id in result.fixtures
        row: TestMeasure = {
            "test": test_id if fixture else result.test_labels[test_id],
            "s": elapsed, "status": status,
            "kind": "fixture" if fixture else "test",
            "cpu_s": result.cpu_times.get(test_id, 0.0),
            "child_cpu_s": result.child_times.get(test_id, 0.0),
            "starts": result.starts.get(test_id, {}),
        }
        rows.append(row)
    return rows


def finish_shift_log(log: Path, label: str, write: Callable[[str], None], *, failed: bool) -> None:
    """Print the distinct shifted reads only when the call fails."""
    try:
        if failed and log.is_file():
            reads = sorted(set(log.read_text(encoding="utf-8").splitlines()))
            if reads:
                write(f"Shifted configuration reads for {label}")
                for read in reads:
                    write(f"  {read}")
    except (OSError, UnicodeError):
        pass
    finally:
        try:
            log.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def trace_fixture_shifts(name: str, index: int) -> Generator[None]:
    """Give each unittest setup call its own shift read log."""
    directory, select_log = TimedResult.shift_directory, TimedResult.select_shift_log
    if directory is None or select_log is None or not name.startswith(("setUpModule (", "setUpClass (")):
        yield
        return
    log = directory / f"shift-fixture-{index}"
    previous = select_log(str(log))
    failed = False
    try:
        yield
    except unittest.SkipTest:
        raise
    except Exception:
        failed = True
        raise
    finally:
        _ = select_log(previous)
        finish_shift_log(log, name, lambda line: print(line, file=sys.stderr), failed=failed)


@contextmanager
def preserve_child_shift_log(shift_environment: Callable[[], dict[str, str]]) -> Generator[None]:
    """Pass the active read log through subprocess environment replacements."""
    from scripts.lib import conf_reads

    popen = subprocess.Popen
    initialize = cast(Callable[..., None], popen.__init__)
    parameters = tuple(signature(initialize).parameters)
    env_index = parameters.index("env") - 1

    @wraps(initialize)
    def launch(process: object, *arguments: object, **options: object) -> None:
        additions = shift_environment()
        if child_log is not None:
            argv = arguments[0] if arguments else options.get("args")
            if isinstance(argv, (list, tuple)):
                command = cast(Sequence[object], argv)
                if (len(command) >= 9 and list(command[1:3]) == ["-I", "-S"]
                        and str(command[3]).endswith("/process_supervisor.py")):
                    wrapped = [*command[:3], "-c", guardian_code, *command[3:]]
                    if arguments:
                        arguments = (wrapped, *arguments[1:])
                    else:
                        options["args"] = wrapped
            additions = {**additions, "L643_CHILD_LOG": str(child_log), "L643_TEST": current_test}
        if additions:
            positional = len(arguments) > env_index
            supplied = arguments[env_index] if positional else options.get("env")
            if supplied is not None or any(os.environ.get(key) != value for key, value in additions.items()):
                inherited = os.environ if supplied is None else supplied
                environment = dict(cast(Mapping[str | bytes, str | bytes], inherited))
                if module_log := additions.get(conf_reads.CONF_READ_LOG):
                    log_name = conf_reads.CONF_READ_LOG
                    private_logs = (environment.get(log_name), environment.get(os.fsencode(log_name)))
                    if any(log is not None and os.fsdecode(log) != module_log for log in private_logs):
                        conf_reads.unresolved_input()
                        del additions[log_name], additions[conf_reads.CONF_INPUT_SCOPE]
                        _ = environment.pop(conf_reads.CONF_INPUT_SCOPE, None)
                        _ = environment.pop(os.fsencode(conf_reads.CONF_INPUT_SCOPE), None)
                for key, value in additions.items():
                    _ = environment.pop(os.fsencode(key), None)
                    environment[key] = value
                if positional:
                    arguments = (*arguments[:env_index], environment, *arguments[env_index + 1:])
                else:
                    options["env"] = environment
        initialize(process, *arguments, **options)
        if child_log is not None:
            try:
                child = cast("subprocess.Popen[bytes]", process)
                launch_tests[child.pid] = current_test
                args = cast(Sequence[str | bytes], child.args)
                child_programs[child.pid] = program_key([args] if isinstance(args, (str, bytes)) else args)
            except Exception:
                pass

    waitpid = os.waitpid
    safe = cast(object, getattr(subprocess, "_del_safe"))
    poll_wait = cast(object, getattr(safe, "waitpid"))
    setattr(os, "waitpid", measured_wait)
    setattr(safe, "waitpid", measured_wait)
    setattr(popen, "__init__", launch)
    try:
        yield
    finally:
        setattr(popen, "__init__", initialize)
        setattr(os, "waitpid", waitpid)
        setattr(safe, "waitpid", poll_wait)


@contextmanager
def fixture_measures(suite: unittest.TestSuite | unittest.TestCase
                     ) -> Generator[list[FixtureMeasure], None, None]:
    """Measure fixture calls without changing unittest's fixture dispatch."""
    rows: list[FixtureMeasure] = []
    restorations: list[tuple[object, str, dict[str, object]]] = []
    classes: set[type[unittest.TestCase]] = set()
    modules: set[str] = set()
    pending: list[tuple[object, str, Callable[[], object], str, bool]] = []
    depth = 0

    def measured(function: Callable[[], object], name: str) -> Callable[[], object]:
        @wraps(function)
        def call() -> object:
            nonlocal depth
            if depth:
                return function()
            depth += 1
            cpu, _ = cpu_sample()
            started = time.perf_counter()
            try:
                with trace_fixture_shifts(name, len(rows)):
                    return function()
            finally:
                depth -= 1
                rows.append({"kind": "fixture", "test": name,
                             "s": time.perf_counter() - started,
                             "cpu_s": cpu_sample()[0] - cpu})
        return call

    def install(owner: object, name: str, function: Callable[[], object], label: str,
                *, class_method: bool = False) -> None:
        original = {name: vars(owner)[name]} if name in vars(owner) else {}
        restorations.append((owner, name, original))
        if class_method and isinstance(function, MethodType):
            unbound = cast(Callable[[type[unittest.TestCase]], object], function.__func__)

            def class_call(cls: type[unittest.TestCase]) -> object:
                return measured(lambda: unbound(cls), f"{name} ({cls.__module__}.{cls.__qualname__})")()

            setattr(owner, name, classmethod(class_call))
        elif class_method:
            setattr(owner, name, staticmethod(measured(function, label)))
        else:
            setattr(owner, name, measured(function, label))

    def visit(test: unittest.TestSuite | unittest.TestCase) -> None:
        if isinstance(test, unittest.TestSuite):
            for child in test:
                visit(child)
            return
        cls = type(test)
        if cls not in classes:
            classes.add(cls)
            for name in ("setUpClass", "tearDownClass", "doClassCleanups"):
                value = cast(object, getattr(cls, name))
                if value is None:
                    continue
                pending.append((cls, name, cast(Callable[[], object], value), f"{name} ({cls.__module__}.{cls.__qualname__})", True))
        module_name = cls.__module__
        if module_name not in modules:
            modules.add(module_name)
            module = sys.modules.get(module_name)
            if module is None:
                return
            for name in ("setUpModule", "tearDownModule"):
                if name in vars(module):
                    value = cast(object, getattr(module, name))
                    if value is None:
                        continue
                    pending.append((module, name, cast(Callable[[], object], value), f"{name} ({module_name})", False))

    try:
        visit(suite)
        for owner, name, function, label, class_method in pending:
            install(owner, name, function, label, class_method=class_method)
        install(unittest_case, "doModuleCleanups", unittest_case.doModuleCleanups, "doModuleCleanups")
        yield rows
    finally:
        for owner, name, original in reversed(restorations):
            if name in original:
                setattr(owner, name, original[name])
            else:
                delattr(owner, name)


def fixture_label(label: str) -> str:
    operation, opening, owner = label.partition(" (")
    if not opening:
        return label
    parts = owner.removesuffix(")").split(".")
    count = 1 if operation.endswith("Module") else 2
    return f"{operation} ({'.'.join(parts[-count:])})"


def write_times(path: Path, result: TimedResult, wall_s: float, startup: float,
                fixtures: list[FixtureMeasure], config_reads: Sequence[str] | NoConfigReadLog) -> None:
    """Replace the output file without changing the test result on failure."""
    temporary = ""
    try:
        own = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        tests = test_times(result)
        for row in tests:
            if row["test"] in result.fixtures:
                row["cpu_s"] = sum(
                    fixture["cpu_s"] for fixture in fixtures if fixture["test"] == row["test"])
        for measure in [*tests, *fixtures]:
            measure["test"] = fixture_label(measure["test"])
        times: dict[str, object] = {
            "wall_s": wall_s,
            "cpu_s": startup_cpu_s + own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime,
            "startup_cpu_s": startup,
            "starts": module_starts,
            "python_children": child_measures(),
            "reaped": reaped,
            "tests_s": sum(test["s"] for test in tests),
            "tests_run": result.testsRun,
            "failures": len(result.failures),
            "errors": len(result.errors),
            "skipped": len(result.skipped),
            "tests": tests,
            "fixtures": fixtures,
        }
        if not isinstance(config_reads, NoConfigReadLog):
            times["config_reads"] = sorted(set(config_reads))
        times["folder_scans"] = sorted(TimedRunner.scanned_folders)
        times["content_reads"] = sorted(TimedRunner.read_contents)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as handle:
            temporary = handle.name
            json.dump(times, handle)
            _ = handle.write("\n")
        os.replace(temporary, path)
    except Exception as error:
        detail = str(error).replace("\n", " ")
        print(f"test times not written: {detail}", file=sys.stderr)
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


class TimedRunner(unittest.TextTestRunner):
    resultclass: Callable[[TestOutput, bool, int], TimedResult] = TimedResult
    destination: ClassVar[TimesOutput | NoTimesOutput] = NoTimesOutput()
    scanned_folders: ClassVar[set[str]] = set()
    read_contents: ClassVar[set[str]] = set()

    @override
    def run(self, test: unittest.TestSuite | unittest.TestCase) -> unittest.TextTestResult:
        startup = startup_cpu_s + cpu_sample()[0]
        with fixture_measures(test) as fixtures:
            result = super().run(test)
        wall_s = time.perf_counter() - _STARTED_AT
        if isinstance(self.destination, TimesOutput):
            log = self.destination.config_log
            reads = log.read_text(encoding="utf-8").splitlines() if isinstance(log, Path) else log
            write_times(self.destination.path, cast(TimedResult, result), wall_s, startup, fixtures, reads)
        return result


@dataclass(frozen=True)
class GateModuleLease:
    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.resolve())


@dataclass(frozen=True)
class UnleasedGateJob:
    """A gate job without a module lease. The runner keeps its folder leases in the gate's TMPDIR."""


@dataclass(frozen=True)
class DirectModuleRun:
    """A direct run. The runner keeps its folder leases in the test-runs folder of the start_dir checkout.

    A checkout without a modeled output uses `$TMPDIR/test-runs` instead.
    """
    parent: PreparedTestRunsParent


RunnerFolderOwner = GateModuleLease | UnleasedGateJob | DirectModuleRun


def runner_folder_owner(start_dir: Path) -> RunnerFolderOwner:
    if root := os.environ.pop("MERGE_GATE_MODULE_DIR", ""):
        return GateModuleLease(Path(root))
    if not isinstance(gate_parent(), UnverifiedGateParent):
        return UnleasedGateJob()
    from scripts.lib import git_files
    from scripts.lib.testing_folders import prepare_test_runs_parent, use_test_runs_parent

    try:
        checkout = git_files.locate(start_dir).toplevel
    except git_files.GitFilesError:
        checkout = Path(checkout_root(str(start_dir)) or start_dir)
    parent = prepare_test_runs_parent(checkout)
    use_test_runs_parent(parent)
    return DirectModuleRun(parent)


@contextmanager
def runner_folder(owner: RunnerFolderOwner, name: str) -> Generator[Path]:
    if isinstance(owner, GateModuleLease):
        folder = owner.root / name
        creator = os.getpid()
        from scripts.lib import build_folders, conf_reads

        stage = build_folders.removal_stage_path(folder)
        with ExitStack() as scope:
            with conf_reads.without_recording():
                gate = build_folders.gate_module_boundary(owner.root, configured=False)
                parent = scope.enter_context(build_folders.authorized_removal_parent(folder, root=gate or owner.root))
                shared = gate is not None and any(
                    name.root == gate for name in build_folders.removal_publication_names(parent, folder, gate=gate))
                publication = build_folders.host_publications if shared else nullcontext
                with publication():
                    _ = scope.enter_context(build_folders.hold_removal_names(folder, parent, stage, gate=gate if shared else None))
                os.mkdir(folder.name, mode=0o700, dir_fd=parent.directory)
                allocated = parent.check_entry(folder.name)
            try:
                with build_folders.independent_publications():
                    yield folder
            finally:
                # The supervisor reaps all descendants before it removes the folders.
                if os.getpid() == creator:
                    boundary = build_folders.use_gate_publication_root(gate) if shared and gate is not None else nullcontext()
                    with conf_reads.without_recording(), publication(), boundary:
                        removed = build_folders.remove_build_folder(
                            folder, parent=parent, expected=allocated, repair_access=True, reserved_stage=stage)
                    if not removed:
                        print(f"kept {folder}: the gate module folder could not be removed", file=sys.stderr)
    elif isinstance(owner, DirectModuleRun):
        from scripts.lib import build_folders

        request = build_folders.UniqueBuildFolder(f"{name}-", build_folders.ExplicitBuildParent(owner.parent))
        with build_folders.temporary_build_folder(request) as folder:
            yield folder
    else:
        from scripts.lib import build_folders

        with build_folders.tool_folder(name) as folder:
            yield folder


def main(owner: RunnerFolderOwner, run_root: Path) -> None:
    global child_log
    sys.addaudithook(count_start)
    # The record switch is for this runner alone: start_watch read it before the test process started.
    # A test that starts gate code or a nested runner must not inherit the gate's recording state.
    _ = os.environ.pop(RECORD_USED_READS, None)
    record_inputs = os.environ.pop(RECORD_MODULE_INPUTS, None) == "1"
    violation_log = (owner.root if isinstance(owner, GateModuleLease) else run_root) / "live-config-writes"
    try:
        from scripts.lib import conf_reads
    except ImportError:
        from importlib.util import find_spec

        if find_spec("scripts.lib.conf_reads") is not None:
            raise
        run_module(NoConfigReadLog(), run_root, violation_log)
        return

    with ExitStack() as cleanup:
        temporary = (owner.root / "config-reads" if isinstance(owner, GateModuleLease)
                     else cleanup.enter_context(runner_folder(owner, "config-reads")))
        child_log = temporary / f"python-{os.getpid()}.jsonl"
        child_log.touch(mode=0o600)
        _ = os.environ.pop("L643_CHILD_LOG", None)
        _ = os.environ.pop("L643_TEST", None)
        log = temporary / "reads"
        log.touch()
        TimedResult.shift_directory = log.parent
        TimedResult.select_shift_log = conf_reads.set_shift_read_log
        previous = conf_reads.set_shift_read_log(str(log.parent / "shift-module"))
        _ = cleanup.callback(conf_reads.set_shift_read_log, previous)
        scope = None
        if os.environ.get(conf_reads.CONF_INPUT_SCOPE):
            conf_reads.unresolved_input()
            _ = os.environ.pop(conf_reads.CONF_INPUT_SCOPE, None)
        if record_inputs and os.environ.get(USED_READS_LOG):
            from scripts.lib import conf

            scope = conf_reads.ConfigInputScope(Path(__file__).absolute().parents[2], conf.directory().absolute())
        with conf_reads.record_reads(log, scope), preserve_child_shift_log(conf_reads.shift_child_environment):
            run_module(log, run_root, violation_log)


def run_module(config_log: Path | NoConfigReadLog, run_root: Path, violation_log: Path) -> None:
    start_dir, pattern, *tests = sys.argv[1:]
    output = os.environ.pop("TEST_TIMES_OUT", None)
    TimedRunner.destination = NoTimesOutput() if output is None else TimesOutput(Path(output), config_log)
    try:
        names: list[str] = []
        for path in sorted(Path(start_dir).resolve().glob(pattern)):
            candidates: list[tuple[str, ...]] = []
            for entry in sys.path:
                base = Path(entry).resolve()
                if path.is_relative_to(base):
                    parts = path.relative_to(base).with_suffix("").parts
                    if all(part.isidentifier() for part in parts):
                        candidates.append(parts)
            names.append(".".join(max(candidates, key=len, default=(path.stem,))))
        if tests:
            # A gate rerun names the failed tests of its module.
            names = [f"{module}.{test}" for module in names for test in tests]
        # The guard reads this file, so the read audit starts after it.
        with guard_live_config(Path.home() / ".claude" / "config", run_root, violation_log):
            if isinstance(TimedRunner.destination, TimesOutput):
                TimedRunner.scanned_folders = set()
                TimedRunner.read_contents = set()
                sys.addaudithook(RepositoryReadAudit(Path(__file__).absolute().parents[2], TimedRunner.scanned_folders,
                                                    TimedRunner.read_contents))
            used_log = os.environ.pop(USED_READS_LOG, "")
            roots = record_roots(Path(__file__).absolute().parents[2],
                                            Path(os.environ.get("TMPDIR", "/tmp")))
            suite = unittest.defaultTestLoader.loadTestsFromNames(names)
            from scripts.lib import build_folders

            # The guest roots and host home are for this runner's folders. A test uses its own fixture state.
            with build_folders.without_guest_runner_state():
                result = TimedRunner(warnings=None if cast(list[str], sys.warnoptions) else "default").run(suite)
            if used_log:
                log_imports(roots, used_log)
        sys.exit(1 if not result.wasSuccessful() else 5 if result.testsRun == 0 and not result.skipped else 0)
    except SystemExit:
        if "scripts.message.session_send_test_support" in sys.modules:
            from scripts.message import session_send_test_support

            if session_send_test_support.real_sender_was_started():
                print(f"{pattern}: started the real scripts/message/send.py", file=sys.stderr)
                sys.exit(1)
        raise


@contextmanager
def private_run_roots(owner: RunnerFolderOwner) -> Generator[Path]:
    """Keep imported run roots and child processes under one private folder, and stop detached Git maintenance.

    A commit starts detached maintenance, which writes in .git/objects after the commit returns.
    A fixture folder removal at that time fails. This command-line config stays in force when a test
    sets GIT_CONFIG_GLOBAL; a test that drops the GIT_ variables adds git_test_support.NO_DETACHED_MAINTENANCE.
    """
    count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    git_config = {"GIT_CONFIG_COUNT": str(count + 1), f"GIT_CONFIG_KEY_{count}": "maintenance.auto",
                  f"GIT_CONFIG_VALUE_{count}": "false"}
    names = ("SCRATCH_ROOT", "ASTRA_REVIEW_DIR", *git_config)
    previous = {name: os.environ[name] for name in names if name in os.environ}
    with ExitStack() as cleanup:
        root = cleanup.enter_context(runner_folder(owner, "test-run-roots"))
        if isinstance(owner, GateModuleLease):
            _ = cleanup.enter_context(runner_folder(owner, "config-reads"))
        try:
            os.environ.update(git_config, SCRATCH_ROOT=str(root / "scratch"), ASTRA_REVIEW_DIR=str(root / "astra"))
            yield root
        finally:
            for name in names:
                _ = os.environ.pop(name, None)
            os.environ.update(previous)


def start_collection() -> None:
    """Keep runner startup objects out of later collections, then collect test objects as usual.

    A collection skips frozen objects, so a forked test child keeps their memory pages shared.
    """
    gc.freeze()
    gc.enable()


def run_with_descendant_cleanup(
        owner: RunnerFolderOwner, cleanup: ExitStack,
        run: Callable[[RunnerFolderOwner, Path], None] = main) -> None:
    """Use kernel events while the supervisor reaps every adopted descendant."""
    global startup_cpu_s
    from scripts.lib.descendants import adopt_descendants

    if not adopt_descendants():
        start_collection()
        run(owner, cleanup.enter_context(private_run_roots(owner)))
        return
    parent = gate_parent(consume=True)
    libc = ctypes.CDLL(None, use_errno=True)
    watched = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGCHLD)
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    previous_sigchld = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal_set = (ctypes.c_ulong * 16)()
    _ = cast(int, libc.sigemptyset(ctypes.byref(signal_set)))
    for number in watched:
        _ = cast(int, libc.sigaddset(ctypes.byref(signal_set), number))
    signal_fd = cast(int, libc.signalfd(-1, ctypes.byref(signal_set), os.O_CLOEXEC | os.O_NONBLOCK))
    if signal_fd < 0:
        raise OSError(ctypes.get_errno(), "cannot watch runner signals")
    parent_fds: list[int] = []
    if not isinstance(parent, UnverifiedGateParent):
        # No test child exists before the parent-death handoff completes.
        parent_fds.append(os.pidfd_open(int(parent.pid)))
        if cast(int, libc.prctl(1, 0, 0, 0, 0)) != 0:
            raise OSError(ctypes.get_errno(), "cannot watch the gate parent")
    run_root = cleanup.enter_context(private_run_roots(owner))
    watch = (start_watch(owner.root, run_root / "used-reads.log") if isinstance(owner, GateModuleLease)
             else NoChildReadWatch())
    watch_fds = [watch.descriptor] if isinstance(watch, ChildReadWatch) else []
    usage = resource.getrusage(resource.RUSAGE_SELF)
    supervisor = os.getpid()
    # The test process writes one byte when its run returns or raises. A process that ends without the byte
    # stopped inside a test, for example at an exec or an os._exit, so its exit status is not a test result.
    finished_read, finished_write = os.pipe()
    start_collection()
    test_pid = os.fork()
    if test_pid == 0:
        for descriptor in [signal_fd, *parent_fds, *watch_fds, finished_read]:
            os.close(descriptor)
        if cast(int, libc.prctl(1, signal.SIGKILL, 0, 0, 0)) != 0:
            raise OSError(ctypes.get_errno(), "cannot set the test parent death signal")
        if os.getppid() != supervisor:
            os.kill(os.getpid(), signal.SIGKILL)
        startup_cpu_s = usage.ru_utime + usage.ru_stime
        _ = signal.signal(signal.SIGCHLD, previous_sigchld)
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        try:
            run(owner, run_root)
        finally:
            _ = os.write(finished_write, b"1")
        return
    os.close(finished_write)
    status = 0
    received = 0
    test_fd = os.pidfd_open(test_pid)
    try:
        while True:
            ready, _, _ = select.select([signal_fd, test_fd, *parent_fds, *watch_fds], [], [])
            if isinstance(watch, ChildReadWatch) and watch.descriptor in ready:
                watch.drain()
            if any(descriptor in ready for descriptor in parent_fds):
                received = signal.SIGKILL
                break
            if signal_fd in ready:
                number = int.from_bytes(os.read(signal_fd, 128)[:4], sys.byteorder)
                if number != signal.SIGCHLD:
                    received = number
                    break
            ended = False
            while True:
                pid, child_status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
                if pid == test_pid:
                    status = child_status
                    ended = True
                    break
            if ended:
                break
    finally:
        while True:
            children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
            for child in children:
                try:
                    os.kill(int(child), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                pid, child_status = os.waitpid(-1, 0)
            except ChildProcessError:
                break
            if pid == test_pid:
                status = child_status
        for descriptor in [signal_fd, test_fd, *parent_fds]:
            os.close(descriptor)
    # Every descendant is reaped, so no process holds the write end and the read cannot wait.
    finished = os.read(finished_read, 1) == b"1"
    os.close(finished_read)
    exit_code = os.waitstatus_to_exitcode(status)
    if exit_code == 0 and not received and not finished:
        print("module_run.py: the test process ended before its tests finished", file=sys.stderr, flush=True)
        exit_code = 1
    if isinstance(watch, ChildReadWatch):
        add_used_reads(Path(os.environ["TEST_TIMES_OUT"]), run_root / "used-reads.log", watch,
                       Path(__file__).absolute().parents[2], watch.root / "config-reads" / "reads")
        watch.close()
    cleanup.close()
    if received or exit_code < 0:
        number = received or -exit_code
        if number not in (signal.SIGKILL, signal.SIGSTOP):
            _ = signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
        _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {number})
    _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
    sys.exit(exit_code)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: module_run.py <start_dir> <pattern> [<class>.<test> ...]", file=sys.stderr)
        sys.exit(2)
    with ExitStack() as runner_cleanup:
        from scripts.lib import build_folders

        guest_root = build_folders.GuestRemovalRoot.from_environment()
        if isinstance(guest_root, build_folders.GuestRemovalRoot):
            _ = runner_cleanup.enter_context(build_folders.use_guest_removal_root(guest_root))
            _ = runner_cleanup.enter_context(build_folders.use_gate_publication_root(guest_root.path))
            _ = runner_cleanup.enter_context(build_folders.inherited_guest_publication_home())
        folder_owner = runner_folder_owner(Path(sys.argv[1]).resolve())
        if isinstance(folder_owner, GateModuleLease):
            if (boundary := build_folders.gate_module_boundary(folder_owner.root)) is not None:
                _ = runner_cleanup.enter_context(build_folders.use_gate_publication_root(boundary))
        run_with_descendant_cleanup(folder_owner, runner_cleanup)
