"""Start test modules from one prepared process that already holds the shared imports."""
from __future__ import annotations

import ctypes
import gc
import importlib
import json
import os
import platform
import resource
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import cast, override
from zlib import crc32

SERVE = "--serve"
_CLONE_PARENT = 0x8000
_CLONE_CALLS = {"x86_64": 56, "aarch64": 220}
_MESSAGE_LIMIT = 1 << 20
_START_SECONDS = 120.0
_LIST = Path(__file__).with_name("prepared_modules.txt")


class _BlockedImport(BaseException):
    """The module depends on a module that reads a private value at import."""


class _BlockingFinder:
    def __init__(self, blocked: set[str]) -> None:
        self.blocked: set[str] = blocked

    def find_spec(self, name: str, _path: Sequence[str] | None, _target: ModuleType | None = None, /) -> ModuleSpec | None:
        if name in self.blocked:
            raise _BlockedImport(name)
        return None


class _RecordedValues(dict[bytes, bytes]):
    """Record each module whose import reads a value that differs between test modules."""
    private: set[bytes] = set()
    readers: set[str] = set()

    @override
    def __getitem__(self, key: bytes) -> bytes:
        if key in self.private:
            frame = sys._getframe(1)  # pyright: ignore[reportPrivateUsage]
            while frame is not None:
                if frame.f_code.co_name == "<module>" and frame.f_globals.get("__name__") != "__main__":
                    self.readers.add(str(frame.f_globals.get("__name__")))
                frame = frame.f_back
        return super().__getitem__(key)


def _probe(private: set[bytes]) -> tuple[list[str], set[str]]:
    """Import the listed modules in a child. Return the loaded names in order and the readers of private values."""
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            os.close(reader)
            before = set(sys.modules)
            values = _RecordedValues(cast(dict[bytes, bytes], vars(os.environ)["_data"]))
            values.private = private
            vars(os.environ)["_data"] = values
            failed: list[str] = []
            for name in _LIST.read_text(encoding="utf-8").split():
                try:
                    _ = importlib.import_module(name)
                except Exception:
                    failed.append(name)
            loaded = [name for name in sys.modules if name not in before]
            with os.fdopen(writer, "w") as output:
                json.dump([loaded, sorted(values.readers.union(failed))], output)
        finally:
            os._exit(0)
    os.close(writer)
    with os.fdopen(reader) as source:
        text = source.read()
    _ = os.waitpid(child, 0)
    loaded, readers = cast(tuple[list[str], list[str]], json.loads(text))
    return loaded, set(readers)


def _prepare(root: str) -> None:
    private = {os.fsencode(name) for name, value in os.environ.items() if root in value}
    loaded, blocked = _probe(private)
    finder = _BlockingFinder(blocked)
    sys.meta_path.insert(0, finder)
    skipped = 0
    try:
        for name in loaded:
            if name in blocked or name in sys.modules:
                continue
            try:
                _ = importlib.import_module(name)
            except (_BlockedImport, Exception):
                skipped += 1
    finally:
        sys.meta_path.remove(finder)
    kept = sum(name in sys.modules for name in loaded)
    print(f"prepared modules: {kept} of {len(loaded)} loaded, {len(blocked)} read private values: {sorted(blocked)}",
          file=sys.stderr, flush=True)
    _ = gc.collect()
    gc.freeze()


def _fork_for_parent() -> int:
    """Fork a child of this process's parent, so the gate waits for it as for any job."""
    python = ctypes.pythonapi
    library = ctypes.PyDLL(None, use_errno=True)
    call = _CLONE_CALLS[platform.machine()]
    python.PyOS_BeforeFork()
    pid = cast(int, library.syscall(call, _CLONE_PARENT | signal.SIGCHLD, 0, 0, 0, 0))
    if pid == 0:
        python.PyOS_AfterFork_Child()
        return 0
    python.PyOS_AfterFork_Parent()
    if pid < 0:
        raise OSError(ctypes.get_errno(), "cannot start a prepared test module")
    return pid


def serve(descriptor: int) -> None:
    """Start one child for each request. Return only in a child, with the state of a fresh module runner."""
    channel = socket.socket(fileno=descriptor)
    started = dict(entry.split("=", 1) for entry in map(os.fsdecode, Path("/proc/self/environ").read_bytes().split(b"\0"))
                   if "=" in entry)
    root = started["TEST_TIMES_OUT"].rpartition("/")[0]
    _prepare(root)
    changed = {name: os.environ.get(name) for name in {*started, *os.environ} if started.get(name) != os.environ.get(name)}
    libc = ctypes.CDLL(None, use_errno=True)
    while True:
        message, descriptors, *_ = cast(tuple[bytes, list[int], int, object], socket.recv_fds(channel, _MESSAGE_LIMIT, 1))
        if not message:
            used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
            print(f"prepared modules: process used {sum(row.ru_utime + row.ru_stime for row in used):.2f} CPU s",
                  file=sys.stderr, flush=True)
            os._exit(0)
        if _fork_for_parent():
            os.close(descriptors[0])
            continue
        request = cast(dict[str, object], json.loads(message))
        environment = cast(dict[str, str], request["environment"])
        if cast(int, libc.prctl(1, signal.SIGKILL, 0, 0, 0)) != 0 or os.getppid() != int(environment["GATE_PARENT_PID"]):
            os.kill(os.getpid(), signal.SIGKILL)
        os.setsid()
        for target in (1, 2):
            _ = os.dup2(descriptors[0], target)
        os.close(descriptors[0])
        own = environment["TEST_TIMES_OUT"].rpartition("/")[0]
        for name in set(os.environ) - set(environment):
            del os.environ[name]
        os.environ.update(environment)
        for name, value in changed.items():
            if value is None:
                _ = os.environ.pop(name, None)
            else:
                os.environ[name] = value.replace(root, own)
        tempfile.tempdir = None
        sys.argv[1:] = cast(list[str], request["arguments"])
        _ = channel.send(str(os.getpid()).encode())
        channel.close()
        return


def is_control(module: str) -> bool:
    """Select the modules that start fresh, so a trial can compare the speed of two machines."""
    return crc32(module.encode()) % 10 == 0


class ModuleStarter:
    """Ask the prepared process for one test module process at a time."""

    def __init__(self, channel: socket.socket) -> None:
        self.channel: socket.socket = channel

    def start(self, arguments: Sequence[str], environment: Mapping[str, str], output: int) -> subprocess.Popen[str]:
        message = json.dumps({"arguments": list(arguments), "environment": dict(environment)}).encode()
        _ = socket.send_fds(self.channel, [message], [output])
        reply = self.channel.recv(64)
        if not reply:
            raise OSError("the prepared test process stopped")
        process = cast("subprocess.Popen[str]", subprocess.Popen.__new__(subprocess.Popen))
        vars(process).update(args=list(arguments), pid=int(reply), returncode=None, stdin=None, stdout=None, stderr=None,
                             _child_created=True)
        return process


@contextmanager
def module_starter(command: Sequence[str], repo: Path, environment: Mapping[str, str], descriptors: tuple[int, ...],
                   log: Path) -> Generator[ModuleStarter]:
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with ours, log.open("w") as output:
        ours.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _MESSAGE_LIMIT)
        ours.settimeout(_START_SECONDS)
        with theirs:
            process = subprocess.Popen([*command, SERVE, str(theirs.fileno())], cwd=repo, env=dict(environment),
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                       start_new_session=True, pass_fds=(*descriptors, theirs.fileno()))
        try:
            yield ModuleStarter(ours)
        finally:
            ours.close()
            try:
                _ = process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                _ = process.wait()
            print(log.read_text(errors="replace"), end="", flush=True)
