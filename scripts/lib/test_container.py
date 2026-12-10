"""Prepare the mount namespace for a natedev test module."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack, suppress
from pathlib import Path
from pwd import getpwuid
from secrets import token_hex
import json
import os
import re
import select
import signal
import shutil
import socket
import subprocess
import sys
import time
from typing import cast, final
import unittest

from scripts.lib import build_folders, conf, git_files, process_stop, process_supervisor
from scripts.lib.python_startup import runtime_test_proof


def _git_mounts(checkout: Path, installed: Path, run_folder: Path) -> list[str]:
    """Keep a private Git directory when the checkout links to another repository."""
    link = checkout / ".git"
    if not link.exists():
        return []
    source = git_files.at(checkout)
    linked = source.git_dir.is_relative_to(installed) or source.common_dir.is_relative_to(installed)
    if not linked and not (source.common_dir / "objects/info/alternates").exists():
        return []
    snapshot = run_folder.parent / "container-git"
    pointer = snapshot / "checkout"
    if not pointer.exists():
        snapshot.mkdir(mode=0o700)
        git_dir = snapshot / "git"
        timeout = build_folders.repository_git_timeout()
        _ = subprocess.run(["git", "clone", "--quiet", "--mirror", "--local", "--no-hardlinks", "--dissociate",
                            "--", str(checkout), str(git_dir)], check=True, stdin=subprocess.DEVNULL, timeout=timeout)
        _ = subprocess.run(["git", "--git-dir", str(git_dir), "config", "core.bare", "false"],
                           check=True, stdin=subprocess.DEVNULL, timeout=timeout)
        _ = shutil.copyfile(source.git_dir / "HEAD", git_dir / "HEAD")
        _ = shutil.copyfile(source.git_dir / "index", git_dir / "index")
        for path in source.git_dir.glob("sharedindex.*"):
            _ = shutil.copyfile(path, git_dir / path.name)
        _ = pointer.write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    metadata = pointer if link.is_file() else snapshot / "git"
    return ["--ro-bind", str(metadata), str(link),
            "--ro-bind", str(metadata), str(installed / ".git"),
            "--ro-bind", str(snapshot), str(snapshot)]


_SCOPE_PREFIX = "claude-test-module-"
_SCOPE_PATTERN = re.compile(r"claude-test-module-[a-f0-9]{32}\.scope")
_START_SECONDS = 10


def _account_home() -> Path:
    return Path(getpwuid(os.getuid()).pw_dir)


def _container_argv(executable: str, argv: Sequence[str], checkout: Path, run_folder: Path,
                    ready_fd: int) -> list[str]:
    home = _account_home()
    installed = home / ".claude"
    live_state = home / ".local" / "state"
    if checkout.resolve().is_relative_to(installed.resolve()):
        raise ValueError("A test container requires a copy of the installed checkout")
    state = run_folder / "state"
    state.mkdir(mode=0o700)
    return [
        executable, "--die-with-parent", "--bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc",
        "--bind", str(state), str(live_state), "--ro-bind", str(checkout), str(installed),
        *_git_mounts(checkout, installed, run_folder), "--info-fd", str(ready_fd), "--", *argv,
    ]


def _scope_events(group: str, unit: str) -> Path:
    path = Path(group)
    if not path.is_absolute() or path.name != unit or ".." in path.parts:
        raise ValueError(f"{unit}: invalid module scope {group!r}")
    return process_stop.SYSTEM_CGROUP_ROOT / path.relative_to("/") / "cgroup.events"


def _scope_empty(events: Path) -> bool:
    try:
        lines = events.read_bytes().splitlines()
    except FileNotFoundError:
        # The kernel removes a scope only after its last process exits.
        return True
    if b"populated 0" in lines:
        return True
    if b"populated 1" in lines:
        return False
    raise ValueError(f"{events}: missing population status")


def stop_scope(unit: str, seconds: float, events: Path | None = None) -> None:
    """Stop any remaining scope members and confirm that the scope is empty."""
    if _SCOPE_PATTERN.fullmatch(unit) is None:
        raise ValueError(f"Invalid module scope name {unit!r}")
    if events is None:
        result = subprocess.run(["systemctl", "--user", "show", "--property=ControlGroup", "--value", "--", unit],
                                capture_output=True, text=True, check=True, timeout=seconds)
        group = result.stdout.strip()
        if not group:
            return
        events = _scope_events(group, unit)
    if _scope_empty(events):
        return
    deadline = time.monotonic() + seconds
    status = subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", "--kill-whom=all", "--", unit],
                            capture_output=True, text=True, check=False, timeout=seconds)
    if _scope_empty(events):
        return
    with suppress(FileNotFoundError), events.open("rb") as source:
        poller = select.poll()
        poller.register(source, select.POLLPRI)
        while not _scope_empty(events):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or status.returncode:
                raise OSError(f"{unit}: module scope is still populated {status.stderr.strip()}")
            _ = poller.poll(remaining * 1000)


@final
class ContainerLaunch:
    """Prepare one module launch and keep its scope until cleanup completes."""

    def __init__(self, argv: Sequence[str], checkout: Path, run_folder: Path, environment: dict[str, str],
                 descriptors: tuple[int, ...], resources: ExitStack) -> None:
        program = shutil.which("bwrap")
        if program is None:
            raise ValueError("A test container requires bwrap")
        self._executable = Path(program).resolve(strict=True)
        self.unit = f"{_SCOPE_PREFIX}{token_hex(16)}.scope"
        self._events: Path | None = None
        self._supervisor: int | None = None
        self._stopped = False
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._parent = resources.enter_context(parent)
        self._child = resources.enter_context(child)
        reader, writer = os.pipe()
        self._ready = resources.enter_context(os.fdopen(reader, "rb", buffering=0))
        self._writer = resources.enter_context(os.fdopen(writer, "wb", buffering=0))
        scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
                 *process_stop.scope_slice_args("builds.slice", environment=environment), f"--unit={self.unit}", "--"]
        self.argv = [*scope, *_container_argv(str(self._executable), argv, checkout, run_folder, writer)]
        self.environment = {**environment, runtime_test_proof.GATE_CONTAINER_PROOF_FD: str(child.fileno())}
        self.descriptors = (*descriptors, child.fileno(), writer)

    def confirm(self, pid: int, source: int) -> None:
        """Check the launcher executable and find the supervisor in its scope."""
        self._child.close()
        self._writer.close()
        if not select.select([self._ready], [], [], _START_SECONDS)[0]:
            raise TimeoutError("The test container did not report that it started")
        data = self._ready.read(4096)
        if not data:
            raise ValueError("The test container did not start")
        proof = runtime_test_proof.container_parent_proof(pid, self._executable.stat(), source)
        group = runtime_test_proof.process_cgroup(pid)
        self._events = _scope_events(group, self.unit)
        fields = cast(dict[str, object], json.loads(data))
        supervisor = fields.get("child-pid")
        if type(supervisor) is not int or supervisor <= 1:
            raise ValueError("The test container did not report its supervisor")
        descriptor = os.pidfd_open(supervisor)
        try:
            if os.getpgid(supervisor) != pid or runtime_test_proof.process_cgroup(supervisor) != group:
                raise ValueError("The test supervisor is outside its module scope")
            _ = self._parent.send(proof)
        except BaseException:
            os.close(descriptor)
            raise
        self._supervisor = descriptor

    def terminate(self) -> None:
        """Give the supervisor time to clean up before the scope stops."""
        if self._supervisor is not None:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(self._supervisor, signal.SIGTERM)

    def finish(self, seconds: float) -> None:
        if self._stopped:
            return
        try:
            stop_scope(self.unit, seconds, self._events)
        finally:
            if self._supervisor is not None:
                os.close(self._supervisor)
                self._supervisor = None
        self._stopped = True


@final
class StateFolderCanary(unittest.TestCase):
    def test_state_is_private_and_writable(self) -> None:
        attempt = os.environ.get(build_folders.GATE_MODULE_TEMP_DIR)
        if not attempt or sys.platform != "linux" or conf.local_host_key_name() != "natedev":
            self.skipTest("requires a natedev gate module")
        home = Path.home()
        state = home / ".local" / "state"
        private_state = Path(attempt) / "state"
        self.assertTrue(state.samefile(private_state))
        checkout = home / ".claude"
        self.assertTrue(checkout.samefile(Path(__file__).resolve().parents[2]))
        self.assertTrue(os.statvfs(checkout).f_flag & os.ST_RDONLY)
        witness = "test-container-canary"
        _ = (state / witness).write_text("private state\n", encoding="utf-8")
        self.assertEqual((private_state / witness).read_text(encoding="utf-8"), "private state\n")

    def test_gate_parent_through_bwrap(self) -> None:
        source = Path(__file__).resolve().parents[2]
        command = [str(source / "scripts/lib/py"), "-c", _GATE_FIXTURE, _PROBE, _OTHER_LAUNCHER]
        result = process_supervisor.run(command, cwd=source, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stdout.splitlines(), [
            "verified", "shared Git checkout and private state verified", "scope empty", "refused",
        ])


_PROBE = """
import os
from pathlib import Path
import subprocess
import sys

source, home, checkout, attempt = map(Path, sys.argv[1:])
sys.path.insert(0, str(source))
from scripts.lib.python_startup.runtime_test_proof import VerifiedContainerGateParent, gate_parent

parent = gate_parent()
assert isinstance(parent, VerifiedContainerGateParent) and parent.pid
gate_parent(consume=True)
print("verified", flush=True)
installed = home / ".claude"
state = home / ".local" / "state"
assert list(state.iterdir()) == []
assert state.samefile(attempt / "state")
assert installed.samefile(checkout)
assert os.statvfs(installed).f_flag & os.ST_RDONLY
(state / "witness").write_text("private")
for path in (installed, checkout):
    output = subprocess.check_output(["git", "-C", str(path), "show", "HEAD:fixture"], text=True)
    assert output == "shared Git object"
print("shared Git checkout and private state verified", flush=True)

reader, writer = os.pipe()
if os.fork() == 0:
    os.close(reader)
    os.setsid()
    with (attempt / "descendant.lock").open("wb") as lock:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.write(writer, b"ready")
        os.close(writer)
        import select
        select.select([], [], [], 60)
    os._exit(0)
os.close(writer)
assert os.read(reader, 5) == b"ready"
"""

_OTHER_LAUNCHER = """
import os
import select
import sys

reader, writer = os.pipe()
if os.fork() == 0:
    os.close(reader)
    os.write(writer, b"ready")
    os.close(writer)
    select.select([], [], [], 30)
    os._exit(0)
os.close(writer)
assert os.read(reader, 5) == b"ready"
os.write(int(sys.argv[1]), b'{}')
select.select([], [], [], 30)
"""

_GATE_FIXTURE = """
import fcntl
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from scripts.lib import test_container
from scripts.lib.git_test_support import fixture_git_environment
from scripts.production import gate

source = Path.cwd()
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    home = root / "home"
    state = home / ".local" / "state"
    state.mkdir(parents=True)
    (state / "outside").write_text("host fixture")
    installed = home / ".claude"
    checkout = root / "checkout"
    environment = fixture_git_environment(root)
    def git(*words, cwd):
        subprocess.run(["git", *words], cwd=cwd, env=environment, check=True, capture_output=True)
    git("init", str(installed), cwd=root)
    (installed / "fixture").write_text("shared Git object")
    git("add", "fixture", cwd=installed)
    git("commit", "-m", "Add fixture", cwd=installed)
    git("clone", "--shared", str(installed), str(checkout), cwd=root)
    (checkout / "scripts").symlink_to(source / "scripts", target_is_directory=True)
    assert (checkout / ".git/objects/info/alternates").is_file()

    path = checkout / "scripts/lib/test_container.py"
    attempt = root / "attempt"
    attempt.mkdir()
    log = attempt / "output.log"
    command = [sys.executable, "-I", "-S", "-c", sys.argv[1],
               str(source), str(home), str(checkout), str(attempt)]
    with patch.object(test_container, "_account_home", return_value=home):
        job = gate.start_gate_job("lib", path, command, checkout, environment, log, container=True)
        try:
            status = job.process.wait(timeout=20)
        finally:
            gate.kill_job_group(job)
            job.output.close()
        print(log.read_text(), end="")
        assert status == 0
        assert (attempt / "state/witness").read_text() == "private"
        assert [path.name for path in state.iterdir()] == ["outside"]
        with (attempt / "descendant.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("scope empty")

    def other_launcher(_expected, _argv, _checkout, _attempt, ready):
        return [sys.executable, "-I", "-S", "-c", sys.argv[2], str(ready)]
    with patch.object(test_container, "_container_argv", other_launcher):
        try:
            job = gate.start_gate_job("lib", path, command, checkout, environment, log, container=True)
        except ValueError as error:
            assert str(error) == "The test container has a different executable", error
            print("refused")
        else:
            gate.kill_job_group(job)
            job.output.close()
            raise AssertionError("The gate accepted a different launcher")
"""
