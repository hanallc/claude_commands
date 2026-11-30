"""Record the repository files and folders that a test module uses, with its child processes.

The record has three sources:
1. An audit hook in the test process and in each Python child. It logs file reads, imports, folder
   listings and the files that a started command names. A read inside a copy function is a copy, not a use.
2. An inotify watch on the module temporary folder, in the runner supervisor. It sees the file reads of
   every child, a shell or a compiled program too, in the copies that the tests make.
3. The supervisor maps each path to a repository path and writes the list as `used_reads` in the
   module times. A path in a copy maps to the longest repository path that ends the same way.

A record that can be incomplete (a full event queue or a watch that cannot be added) is not written,
so the module has no record and a selection keeps it.
"""
from __future__ import annotations

import ctypes
import json
import os
import struct
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Final, cast, final

USED_READS_LOG: Final = "USED_READS_LOG"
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
    import sys
    from inspect import currentframe
    from typing import cast

    prefixes = tuple(root.rstrip("/") + "/" for root in roots)
    written: set[str] = set()
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC | os.O_EXCL
    copy_names = frozenset({"copy_file", "copy_with_bytecode", "copy_config_file_fixture"})
    state = {"descriptor": -1}

    def under_roots(path: str) -> bool:
        return path.startswith(prefixes) or path in roots

    def emit(kind: str, path: str) -> None:
        entry = f"{kind}\t{path}"
        if entry in written:
            return
        written.add(entry)
        if state["descriptor"] < 0:
            state["descriptor"] = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
        _ = os.write(state["descriptor"], (entry + "\n").encode("utf-8", "surrogateescape"))

    def absolute(value: object, cwd: str) -> str:
        if isinstance(value, int):
            return os.readlink(f"/proc/self/fd/{value}")
        if isinstance(value, (str, bytes, os.PathLike)):
            text = os.fsdecode(value)
            return os.path.normpath(text if text.startswith("/") else os.path.join(cwd, text))
        return ""

    def frames() -> tuple[bool, bool]:
        """Tell whether a copy function or the import system makes this call."""
        frame = currentframe()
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

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if event not in {"open", "os.scandir", "os.listdir", "subprocess.Popen"}:
            return
        try:
            cwd = os.getcwd()
            if event == "open":
                mode, flags = arguments[1:3]
                if (not isinstance(flags, int) or flags & write_flags
                        or isinstance(mode, str) and (not mode.startswith("r") or "+" in mode)):
                    return
                path = absolute(arguments[0], cwd)
                if not under_roots(path) or not os.path.isfile(path):
                    return
                copy, _ = frames()
                if not copy:
                    emit("f", path)
            elif event == "subprocess.Popen":
                command = arguments[1]
                values = list(cast(list[object], command)) if isinstance(command, (list, tuple)) else [command]
                directory = absolute(arguments[2], cwd) if arguments[2] is not None else cwd
                for value in values:
                    if not isinstance(value, (str, bytes, os.PathLike)):
                        continue
                    path = absolute(value, directory)
                    if under_roots(path) and os.path.isfile(path):
                        emit("f", path)
                if any(os.fsdecode(value) == "ls-files" for value in values
                       if isinstance(value, (str, bytes, os.PathLike))) and under_roots(directory):
                    emit("d", directory)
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
            _ = output.write(f"f\t{file}\n")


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
    if path.startswith(repository + "/"):
        relative = path[len(repository) + 1:]
    elif path.startswith(temporary + "/"):
        parts = path[len(temporary) + 1:].split("/")
        if not folder and len(parts) >= 2 and parts[-2] == "__pycache__":
            parts = [*parts[:-2], parts[-1].split(".", 1)[0] + ".py"]
        relative = next(("/".join(parts[start:]) for start in range(len(parts))
                         if exists(os.path.join(repository, *parts[start:]))), "")
        if not relative:
            return None
    else:
        return None
    if relative.split("/", 1)[0] in {"config", ".git"} or not exists(os.path.join(repository, relative)):
        return None
    return relative.rstrip("/") + "/" if folder else relative


def used_paths(entries: Iterable[str], watched: Iterable[str], repository: str, temporary: str) -> list[str]:
    """Join the log and the watch into sorted repository paths; a folder ends with a slash."""
    used: set[str] = set()
    for line in entries:
        kind, _, path = line.partition("\t")
        mapped = repository_path(path, repository, temporary, folder=kind == "d")
        if mapped is not None:
            used.add(mapped)
    for path in watched:
        mapped = repository_path(path, repository, temporary, folder=False)
        if mapped is not None:
            used.add(mapped)
    return sorted(used)


def add_used_reads(times: Path, log: Path, watch: ChildReadWatch, repository: Path) -> None:
    """Add the record to the module times; leave the times unchanged when the record can be incomplete."""
    temporary = ""
    try:
        watch.drain()
        if not watch.complete or not times.is_file():
            return
        decoded = cast(object, json.loads(times.read_text(encoding="utf-8")))
        if not isinstance(decoded, dict):
            return
        entries = log.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if log.is_file() else []
        record = cast_record(cast(dict[object, object], decoded))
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
    if "TEST_TIMES_OUT" not in os.environ or not sys.platform.startswith("linux"):
        return NoChildReadWatch()
    try:
        watch = ChildReadWatch(module_folder)
    except OSError as error:
        print(f"used reads not recorded: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return NoChildReadWatch()
    os.environ[USED_READS_LOG] = str(log)
    return watch
