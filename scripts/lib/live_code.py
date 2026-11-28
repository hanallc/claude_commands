"""Keep a service on its start commit until its next restart."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from functools import cache
from importlib import import_module
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from importlib.util import spec_from_file_location
from io import BytesIO
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import CodeType, ModuleType
from typing import Callable, Never, cast, override

from scripts.lib import git_files
from scripts.lib import process_start


_EXEC_STARTED_NS = "CLAUDE_LIVE_CODE_EXEC_STARTED_NS"
_NS_PER_SECOND = 1_000_000_000


@cache
def _interpreter_start_ns() -> int:
    executed = os.environ.pop(_EXEC_STARTED_NS, "")
    if executed.isdecimal():
        return int(executed)
    start = (process_start.process_start(os.getpid()) if sys.platform == "darwin"
             else process_start.proc_table_start(os.getpid(), Path("/proc")))
    # An unknown start cannot prove that the Git files predate this interpreter.
    if not isinstance(start, process_start.Started):
        return 0
    if sys.platform == "darwin":
        # The process reader requests the C locale and UTC from ps.
        started = datetime.strptime(start.start, "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        return int(started.timestamp()) * _NS_PER_SECOND
    try:
        for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
            if line.startswith("btime "):
                boot_ns = int(line.split()[1]) * _NS_PER_SECOND
                return boot_ns + int(start.start) * _NS_PER_SECOND // os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        pass
    return 0


@cache
def _move_reader() -> Callable[[], AbstractContextManager[object]]:
    try:
        lock = import_module("scripts.lib.checkout_move_lock")
    except ModuleNotFoundError as error:
        if error.name != "scripts.lib.checkout_move_lock":
            raise
        return nullcontext
    return cast(Callable[[], AbstractContextManager[object]], getattr(lock, "shared"))


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


class _GitFile:
    """Read a Git file again only after its identity or time changes."""

    def __init__(self, path: Path) -> None:
        self.path: Path = path
        self.saved: tuple[tuple[int, ...], str] = ((), "")

    def read(self) -> str:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self.saved = (), ""
            return ""
        stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        saved_stamp, text = self.saved
        if stamp != saved_stamp:
            text = _read(self.path)
            self.saved = stamp, text
        return text

    def changed_after(self, started_ns: int) -> bool:
        stamp, _ = self.saved
        return bool(stamp and max(stamp[-2:]) > started_ns)


class _GitHead:
    def __init__(self, checkout: git_files.Checkout) -> None:
        self.directory: Path = checkout.git_dir
        self.common: Path = checkout.common_dir
        self.head: _GitFile = _GitFile(self.directory / "HEAD")
        self.loose: _GitFile = self.head
        self.packed: _GitFile = _GitFile(self.common / "packed-refs")
        self.move_marker: Path = self.directory / "waiting-rows.move"

    def revision(self) -> str:
        head = self.head.read()
        if head.startswith("ref: refs/"):
            ref = head.removeprefix("ref: ")
            path = self.common / ref
            loose = self.loose
            if loose.path != path:
                loose = self.loose = _GitFile(path)
            head = loose.read()
            if not head:
                suffix = " " + ref
                head = next((line.removesuffix(suffix) for line in self.packed.read().splitlines()
                             if line.endswith(suffix)), "")
            else:
                self.packed.saved = (), ""
        else:
            self.loose = self.head
            self.packed.saved = (), ""
        return head if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else ""

    def changed_after(self, started_ns: int) -> bool:
        return any(file.changed_after(started_ns) for file in (self.head, self.loose, self.packed))


class CheckoutCode:
    """Track the Git commit for one service checkout."""

    def __init__(self, checkout: Path, *, guard_imports: bool = False, keep_fds: Iterable[int] = ()) -> None:
        self.checkout: Path = checkout.resolve()
        try:
            self._head: _GitHead | None = _GitHead(git_files.at(self.checkout))
        except git_files.NotACheckout:
            self._head = None
        self.start_revision: str = ""
        if guard_imports:
            self._start_guarded(keep_fds)
        else:
            self.start_revision = self.revision()

    def _start_guarded(self, keep_fds: Iterable[int]) -> None:
        head = self._head
        if head is None:
            return
        overlapped = head.move_marker.is_file()
        started_ns = _interpreter_start_ns()
        while True:
            with _move_reader()():
                if not head.move_marker.is_file():
                    self.start_revision = head.revision()
                    if not head.move_marker.is_file():
                        overlapped = overlapped or head.changed_after(started_ns)
                        break
                overlapped = True
            time.sleep(0.05)
        if overlapped:
            restart(keep_fds=keep_fds)
        if self.start_revision:
            sys.meta_path.insert(0, _CheckoutFinder(self.checkout, self._pin_import, self._committed_spec))

    def revision(self) -> str:
        """Return the current commit, or an empty string if Git has no HEAD."""
        return self._head.revision() if self._head is not None else ""

    def moved(self) -> bool:
        """Return true when Git publishes a different commit."""
        revision = self.revision()
        return bool(self.start_revision and revision and revision != self.start_revision)

    def _pin_import(self) -> bool:
        # The marker exists before the checkout files change and until the move ends.
        return self._head is not None and (self._head.move_marker.is_file() or self.moved())

    def _committed_spec(self, name: str) -> ModuleSpec | None:
        assert self._head is not None
        path = name.replace(".", "/")
        candidates = (f"{path}/__init__.py", f"{path}.py", path)
        queries = "".join(f"{self.start_revision}:{candidate}\n" for candidate in candidates)
        result = subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", str(self._head.directory), "cat-file", "--batch"],
            input=queries.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        objects = BytesIO(result.stdout)
        for relative in candidates:
            header = objects.readline().split()
            if header[-1:] == [b"missing"]:
                continue
            _, kind, length = header
            data = objects.read(int(length))
            _ = objects.read(1)
            source_path = str(self.checkout / relative)
            if kind == b"blob" and relative.endswith(".py"):
                return spec_from_file_location(name, source_path, loader=_CommittedLoader(name, source_path, data))
            if kind == b"tree" and relative == path:
                spec = ModuleSpec(name, loader=None, is_package=True)
                spec.submodule_search_locations = [source_path]
                return spec
        return None


class _CommittedLoader(SourceFileLoader):
    def __init__(self, name: str, path: str, source: bytes) -> None:
        super().__init__(name, path)
        self.source: bytes = source

    @override
    def get_code(self, fullname: str) -> CodeType:
        return self.source_to_code(self.source, self.path)


class _CheckoutLoader(SourceFileLoader):
    def __init__(self, name: str, path: str, pin_import: Callable[[], bool],
                 committed_spec: Callable[[str], ModuleSpec | None]) -> None:
        super().__init__(name, path)
        self.pin_import: Callable[[], bool] = pin_import
        self.committed_spec: Callable[[str], ModuleSpec | None] = committed_spec

    @override
    def get_code(self, fullname: str) -> CodeType | None:
        with _move_reader()():
            if not self.pin_import():
                try:
                    code = super().get_code(fullname)
                except (ImportError, OSError, SyntaxError):
                    if not self.pin_import():
                        raise
                else:
                    if not self.pin_import():
                        return code
            spec = self.committed_spec(fullname)
            if spec is None or not isinstance(spec.loader, _CommittedLoader):
                raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
            return spec.loader.get_code(fullname)


class _CheckoutFinder(MetaPathFinder):
    def __init__(self, checkout: Path, pin_import: Callable[[], bool],
                 committed_spec: Callable[[str], ModuleSpec | None]) -> None:
        self.scripts: Path = checkout / "scripts"
        self.pin_import: Callable[[], bool] = pin_import
        self.committed_spec: Callable[[str], ModuleSpec | None] = committed_spec

    @override
    def find_spec(self, fullname: str, path: Sequence[str] | None = None,
                  target: ModuleType | None = None) -> ModuleSpec | None:
        if fullname != "scripts" and not fullname.startswith("scripts."):
            return None
        with _move_reader()():
            reading_live_files = not self.pin_import()
            spec = PathFinder.find_spec(fullname, path, target) if reading_live_files else None
            if not reading_live_files or self.pin_import():
                spec = self.committed_spec(fullname)
                if spec is None:
                    raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
                return spec
            if spec is not None and isinstance(spec.loader, SourceFileLoader):
                loader = spec.loader
                if Path(loader.path).is_relative_to(self.scripts):
                    spec.loader = _CheckoutLoader(fullname, loader.path, self.pin_import, self.committed_spec)
            return spec


def start(checkout: Path, *, keep_fds: Iterable[int] = ()) -> CheckoutCode:
    """Restart after an overlapping move, then guard imports from the start commit."""
    return CheckoutCode(checkout, guard_imports=True, keep_fds=keep_fds)


def restart(*, keep_fds: Iterable[int] = (), extra_env: Mapping[str, str] | None = None) -> Never:
    """Replace this interpreter and keep the requested descriptors open."""
    for descriptor in keep_fds:
        os.set_inheritable(descriptor, True)
    environment = dict(os.environ)
    if extra_env is not None:
        environment.update(extra_env)
    environment[_EXEC_STARTED_NS] = str(time.time_ns())
    os.execve(sys.executable, sys.orig_argv, environment)
