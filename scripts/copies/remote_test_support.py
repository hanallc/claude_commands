"""Run the remote copy commands against private local hosts."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from importlib import import_module
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import sys
from types import SimpleNamespace
from typing import cast, final
from unittest import mock

from scripts.copies import copies
from scripts.lib import process_group
from scripts.lib.helper_tree_test_support import COPY_HELPERS, copy_helpers

from scripts.copies.copies_test_support import copies_environment
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.test_hang_guard import FixtureHang, LauncherHangGuard
from scripts.mac_test import floor_claims


@final
class ClaimServer:
    """Run the claim server with warm imports and its real pipe lifetime."""

    def __init__(self, command: list[str], **options: object) -> None:
        incoming, sending = os.pipe()
        reading, outgoing = os.pipe()
        self.ended, ending = os.pipe()
        _ = sys.stdout.flush()
        _ = sys.stderr.flush()
        self.pid = os.fork()
        if self.pid == 0:
            _ = os.dup2(incoming, 0)
            _ = os.dup2(outgoing, 1)
            with open(os.devnull, "w") as errors:
                _ = os.dup2(errors.fileno(), 2)
            os.closerange(3, ending)
            os.closerange(ending + 1, os.sysconf("SC_OPEN_MAX"))
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
                if signal.getsignal(sig) != signal.SIG_IGN:
                    _ = signal.signal(sig, signal.SIG_DFL)
            sys.stdin = open(0, encoding="utf-8")
            sys.stdout = open(1, "w", encoding="utf-8")
            sys.stderr = open(2, "w", encoding="utf-8")
            status = 1
            try:
                if command[0] == "ssh":
                    os.environ["MAC_TEST_STATE_DIR"] = os.environ["REMOTE_CLAIM_STATE"]
                    arguments = shlex.split(command[-1])
                    source = arguments.index("-c") + 1
                    sys.argv = ["-c", *arguments[source + 1:]]
                    exec(arguments[source], {"__name__": "__main__"})
                else:
                    sys.argv = command[1:]
                    _ = runpy.run_path(command[1], run_name="__main__")
                status = 0
            except SystemExit as result:
                status = result.code if isinstance(result.code, int) else 1
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(status)
        os.close(incoming)
        os.close(outgoing)
        os.close(ending)
        encoding = cast(str, options.get("encoding", "utf-8"))
        self.stdin = os.fdopen(sending, "w", encoding=encoding)
        self.stdout = os.fdopen(reading, encoding=encoding)
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.returncode = os.waitstatus_to_exitcode(status)
                os.close(self.ended)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.poll() is None:
            if not select.select([self.ended], [], [], timeout)[0]:
                raise subprocess.TimeoutExpired("claim server", cast(float, timeout))
            _, status = os.waitpid(self.pid, 0)
            self.returncode = os.waitstatus_to_exitcode(status)
            os.close(self.ended)
        return cast(int, self.returncode)

    def terminate(self) -> None:
        os.kill(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        os.kill(self.pid, signal.SIGKILL)


@contextmanager
def warm_claim_servers() -> Generator[None]:
    """Keep the real claim commands, locks and replies without cold imports."""
    _ = import_module("scripts.mac_test.mac_test")
    transport = SimpleNamespace(Popen=ClaimServer, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
                                TimeoutExpired=subprocess.TimeoutExpired)
    with mock.patch.object(floor_claims, "subprocess", transport):
        yield


@final
class _ProcListing:
    """Give the /proc scan only the listed processes, in the form of os.scandir."""

    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self._entries = iter(entries)

    def __enter__(self) -> Iterator[os.DirEntry[str]]:
        return self._entries

    def __exit__(self, *_: object) -> None:
        return None


@final
class _OwnProcOs:
    """Read each os name at call time, so a test patch of os still reaches tmp_sweep."""

    def __init__(self, scandir: Callable[[str], _ProcListing | Iterator[os.DirEntry[str]]]) -> None:
        self.scandir = scandir

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(os, name))


def _cgroup_folder() -> Path:
    """Return the cgroup v2 folder of this process, or fail the fixture."""
    for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
        hierarchy, _, path = line.partition("::")
        if hierarchy == "0":
            return Path("/sys/fs/cgroup") / path.lstrip("/")
    raise RuntimeError("own_cgroup_process_scan: /proc/self/cgroup has no cgroup v2 line")


@contextmanager
def own_cgroup_process_scan() -> Generator[None]:
    """Let a mirror process scan read only the processes of this test's cgroup tree.

    The private mirrors are under the test root, so only test processes can use them.
    Each start, fork and session of a test stays in its cgroup tree.
    The real tmp_sweep scan reads each listed process; it does not read the rest of the machine.
    """
    if sys.platform != "linux":
        yield
        return
    from scripts.lint import tmp_sweep

    folder = _cgroup_folder()
    scandir = os.scandir

    def listing(path: str) -> _ProcListing | Iterator[os.DirEntry[str]]:
        if path != "/proc":
            return scandir(path)
        members = {pid for procs in folder.rglob("cgroup.procs") for pid in procs.read_text(encoding="ascii").split()}
        with scandir(path) as entries:
            return _ProcListing([entry for entry in entries if not entry.name.isdigit() or entry.name in members])

    with mock.patch.object(tmp_sweep, "os", _OwnProcOs(listing)):
        yield


@contextmanager
def local_remote_transport(root: Path) -> Generator[None]:
    repository = Path(__file__).resolve().parents[2]
    tools = root / "remote-tools"
    tools.mkdir(exist_ok=True)
    _ = copy_helpers(root, *COPY_HELPERS, "config/build_folders.conf", "config/build_targets.conf")
    ssh = tools / "ssh"
    _ = ssh.write_text(f"#!{sys.executable}\n" + '''from getopt import getopt
import os
import sys

_, remote = getopt(sys.argv[1:], '46AaCfGgKkMNnqsTtVvXxYyZ'
                   + 'B:b:c:D:E:e:F:I:i:J:L:l:m:O:o:P:p:Q:R:S:W:w:')
host, *command = remote
environment = dict(os.environ)
if host == 'natedev':
    environment['MAC_TEST_STATE_DIR'] = environment['REMOTE_CLAIM_STATE']
os.execve('/bin/bash', ['bash', '-c', ' '.join(command)], environment)
''')
    ssh.chmod(0o755)
    seed_interpreter_cache(root / "cache")
    with mock.patch.dict(os.environ, {
        **copies_environment(root),
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(repository / "scripts/lib/python_startup"), "CLAUDE_PYTHON": "", "XDG_CACHE_HOME": str(root / "cache"),
        "MAC_TEST_STATE_DIR": str(root / "local-claims"),
        "REMOTE_CLAIM_STATE": str(root / "remote-claims"),
    }):
        yield


@contextmanager
def local_mirror_removal_transport(root: Path) -> Generator[None]:
    """Wait for the fixture's mirror removal command to exit."""
    run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

    def run_local(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
        words = shlex.split(command[-1]) if command and command[0] == "ssh" else []
        if words and words[0].startswith(copies.MIRROR_REMOVAL_DEADLINE_ENV + "="):
            words = words[1:]
        if words[2:3] != ["mirror-remove"]:
            return run(command, **options)
        guard = LauncherHangGuard("local mirror removal")
        try:
            return process_group.run_process_group(command, timeout=guard.remaining())
        except subprocess.TimeoutExpired as error:
            raise FixtureHang(f"{guard.name}: command did not exit within {error.timeout:g} seconds") from error

    transport = SimpleNamespace(**vars(subprocess))
    transport.run = run_local
    with local_remote_transport(root), mock.patch.object(copies, "subprocess", transport):
        yield
