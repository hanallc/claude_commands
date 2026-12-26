"""Prepare one Accounts child for one render."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum, auto
from importlib import import_module
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import time
from typing import BinaryIO, Literal, cast


class ModuleStampUnavailable(Enum):
    UNREADABLE = "unreadable"


def loaded_module_stamps(checkout: Path) -> dict[Path, tuple[int, int] | ModuleStampUnavailable]:
    stamps: dict[Path, tuple[int, int] | ModuleStampUnavailable] = {}
    resolved_directories: dict[Path, Path] = {}
    for module in list(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if not isinstance(filename, str):
            continue
        module_path = Path(filename)
        directory = module_path.parent
        if directory not in resolved_directories:
            resolved_directories[directory] = directory.resolve()
        path = resolved_directories[directory] / module_path.name
        try:
            if module_path.name == ".." or path.is_symlink():
                path = path.resolve()
        except OSError:
            path = module_path.resolve()
        if path.is_relative_to(checkout):
            try:
                stat = path.stat()
                stamps[path] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                stamps[path] = ModuleStampUnavailable.UNREADABLE
    return stamps


READY = b"ready\n"
CHANGED = 75


def accept_request(started_ns: int) -> bool:
    """Read one request and refuse code that changed during or after import."""
    # The page imports these modules late. Include them in the source check before the request.
    _ = import_module("scripts.agents.shutdown_record")
    _ = import_module("scripts.production.change_routing")
    checkout = Path(__file__).resolve().parents[2]
    stamps = loaded_module_stamps(checkout)
    _ = sys.stdout.buffer.write(READY)
    _ = cast(object, sys.stdout.flush())
    if sys.stdin.buffer.readline() != b"page\n":
        return False
    if (any(stamp is ModuleStampUnavailable.UNREADABLE or stamp[0] >= started_ns for stamp in stamps.values())
            or loaded_module_stamps(checkout) != stamps):
        raise SystemExit(CHANGED)
    return True


class ProgramState(Enum):
    LOADING = auto()
    READY = auto()
    GONE = auto()


@dataclass
class Child:
    process: subprocess.Popen[bytes]
    errors: BinaryIO

    @classmethod
    def start(cls, command: tuple[str, ...]) -> Child:
        errors = tempfile.TemporaryFile()
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        except BaseException:
            errors.close()
            raise
        return cls(process, errors)

    def state(self, timeout: float = 0) -> ProgramState:
        output = self.process.stdout
        if output is None or self.process.poll() is not None:
            return ProgramState.GONE
        reader = select.poll()
        reader.register(output, select.POLLIN)
        events = reader.poll(timeout * 1000)
        if not events:
            return ProgramState.LOADING
        return ProgramState.READY if events[0][1] & select.POLLIN else ProgramState.GONE

    def close(self) -> None:
        with self.errors, self.process:
            self.process.kill()

    def render(self, deadline: float, request: bytes) -> subprocess.CompletedProcess[bytes]:
        with self.errors, self.process:
            try:
                output, _ = self.process.communicate(request, timeout=deadline - time.perf_counter())
            except BaseException:
                self.process.kill()
                raise
            _ = self.errors.seek(0)
            return subprocess.CompletedProcess(self.process.args, self.process.returncode,
                                               output, self.errors.read())


@dataclass
class ReadyProgram:
    """The server owns the next child. Each request takes exclusive ownership once."""

    command: tuple[str, ...]
    _lock: threading.Lock = field(default_factory=threading.Lock)
    idle: Child | Literal[ProgramState.GONE] = field(default=ProgramState.GONE, init=False)
    _stopping: threading.Event = field(default_factory=threading.Event)
    _active: set[subprocess.Popen[bytes]] = field(default_factory=set)

    def prepare(self) -> None:
        with self._lock:
            if self.idle is ProgramState.GONE and not self._stopping.is_set():
                with suppress(OSError):
                    self.idle = Child.start((*self.command, "--ready"))

    def reap(self) -> None:
        with self._lock:
            if isinstance(self.idle, Child) and self.idle.process.poll() is not None:
                self.idle.close()
                self.idle = ProgramState.GONE

    def close(self) -> None:
        with self._lock:
            self._stopping.set()
            if isinstance(self.idle, Child):
                self.idle.close()
                self.idle = ProgramState.GONE
            for process in self._active:
                process.kill()
                _ = process.wait()

    def _render(self, deadline: float, request: bytes) -> subprocess.CompletedProcess[bytes] | Literal[ProgramState.GONE]:
        with self._lock:
            if self._stopping.is_set():
                raise OSError("The Accounts server stopped.")
            if time.perf_counter() >= deadline:
                raise subprocess.TimeoutExpired(self.command, 0)
            if request:
                if not isinstance(self.idle, Child):
                    return ProgramState.GONE
                child = self.idle
                self.idle = ProgramState.GONE
                if child.state() is ProgramState.GONE:
                    child.close()
                    return ProgramState.GONE
            else:
                child = Child.start(self.command)
            self._active.add(child.process)
        try:
            return child.render(deadline, request)
        finally:
            with self._lock:
                self._active.remove(child.process)

    def run(self, deadline: float) -> subprocess.CompletedProcess[bytes]:
        try:
            result = self._render(deadline, b"page\n")
            if (result is not ProgramState.GONE and result.returncode != CHANGED
                    and result.stdout.startswith(READY)):
                result.stdout = result.stdout.removeprefix(READY)
                return result
            fresh = self._render(deadline, b"")
            assert fresh is not ProgramState.GONE
            return fresh
        finally:
            self.prepare()
