"""Prepare the mount namespace for a natedev test module."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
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
import tempfile
import time
from typing import BinaryIO, cast, final
import unittest
from unittest.mock import patch

from scripts.lib import build_folders, conf, git_files, process_stop, process_supervisor
from scripts.lib.python_startup import runtime_test_proof


def _git_mounts(checkout: Path, installed: Path, live_state: Path) -> list[str]:
    """Mount borrowed object stores read-only at the paths Git uses."""
    git_dir = checkout / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir() or os.path.lexists(git_dir / "commondir"):
        raise ValueError(f"{checkout}: the test container requires a checkout with its own .git directory")
    objects = git_dir / "objects"
    if not os.path.lexists(objects / "info/alternates"):
        return []
    missing: set[Path] = set()
    deadline = time.monotonic() + build_folders.repository_git_timeout()
    stores, _, unreadable = git_files.object_stores(objects, {}, deadline, on_missing_alternate=missing.add)
    if unreadable:
        raise ValueError(f"{objects}: {unreadable}")
    installed_objects = installed / ".git/objects"
    stores.discard(objects)
    for store in sorted(stores):
        if (live_state.is_relative_to(store) or store.is_relative_to(live_state)
                or (store != installed_objects
                    and (store.is_relative_to(installed) or installed.is_relative_to(store)))):
            raise ValueError(f"{store}: a Git alternate overlaps a protected folder")
    alternates = sorted(stores - missing)
    mounts: list[str] = []
    for store in alternates:
        if store == installed_objects:
            # Keep local objects visible with the borrowed objects at the same path.
            for layer in (*alternates, objects):
                mounts.extend(("--overlay-src", str(layer)))
            mounts.extend(("--ro-overlay", str(store)))
        else:
            mounts.extend(("--ro-bind", str(store), str(store)))
    return mounts


_SCOPE_PREFIX = "claude-test-module-"
_SCOPE_PATTERN = re.compile(r"claude-test-module-[a-f0-9]{32}\.scope")
_START_SECONDS = 10


def _account_home() -> Path:
    return Path(getpwuid(os.getuid()).pw_dir)


def _container_argv(executable: str, argv: Sequence[str], checkout: Path, run_folder: Path,
                    ready_fd: int) -> list[str]:
    home = _account_home()
    installed = (home / ".claude").resolve()
    live_state = (home / ".local" / "state").resolve()
    checkout = checkout.resolve()
    if checkout.is_relative_to(installed):
        raise ValueError("A test container requires a copy of the installed checkout")
    git_mounts = _git_mounts(checkout, installed, live_state)
    state = run_folder / "state"
    state.mkdir(mode=0o700)
    return [
        executable, "--die-with-parent", "--bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc",
        "--bind", str(state), str(live_state), "--ro-bind", str(checkout), str(installed),
        *git_mounts, "--info-fd", str(ready_fd), "--", *argv,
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


@dataclass(frozen=True)
class _PreparingContainer:
    executable: Path
    parent: socket.socket
    child: socket.socket
    ready: BinaryIO
    writer: BinaryIO
    resources: ExitStack


@dataclass(frozen=True)
class _RunningContainer:
    events: Path
    supervisor: int


class _ScopeCleanup:
    """The launch retains only the scope name for cleanup."""


class _StoppedContainer:
    """The scope is empty."""


@final
class ContainerLaunch:
    """Prepare one module launch and keep its scope until cleanup completes."""

    def __init__(self, argv: Sequence[str], checkout: Path, run_folder: Path, environment: dict[str, str],
                 descriptors: tuple[int, ...], resources: ExitStack) -> None:
        program = shutil.which("bwrap")
        if program is None:
            raise ValueError("A test container requires bwrap")
        executable = Path(program).resolve(strict=True)
        self.unit = f"{_SCOPE_PREFIX}{token_hex(16)}.scope"
        opened = resources.enter_context(ExitStack())
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        _ = opened.enter_context(parent)
        _ = opened.enter_context(child)
        reader, writer = os.pipe()
        ready = opened.enter_context(os.fdopen(reader, "rb", buffering=0))
        ready_writer = opened.enter_context(os.fdopen(writer, "wb", buffering=0))
        self._state: _PreparingContainer | _RunningContainer | _ScopeCleanup | _StoppedContainer
        self._state = _PreparingContainer(executable, parent, child, ready, ready_writer, opened)
        scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
                 *process_stop.scope_slice_args("builds.slice", environment=environment), f"--unit={self.unit}", "--"]
        self.argv = [*scope, *_container_argv(str(executable), argv, checkout, run_folder, writer)]
        self.environment = {**environment, runtime_test_proof.GATE_CONTAINER_PROOF_FD: str(child.fileno())}
        self.descriptors = (*descriptors, child.fileno(), writer)

    def confirm(self, pid: int, source: int) -> None:
        """Check the launcher executable and find the supervisor in its scope."""
        state = self._state
        if not isinstance(state, _PreparingContainer):
            raise ValueError("The test container is no longer preparing to start")
        self._state = _ScopeCleanup()
        with state.resources:
            state.child.close()
            state.writer.close()
            if not select.select([state.ready], [], [], _START_SECONDS)[0]:
                raise TimeoutError("The test container did not report that it started")
            data = state.ready.read(4096)
            if not data:
                raise ValueError("The test container did not start")
            proof = runtime_test_proof.container_parent_proof(pid, state.executable.stat(), source)
            group = runtime_test_proof.process_cgroup(pid)
            events = _scope_events(group, self.unit)
            fields = cast(dict[str, object], json.loads(data))
            supervisor = fields.get("child-pid")
            if type(supervisor) is not int or supervisor <= 1:
                raise ValueError("The test container did not report its supervisor")
            descriptor = os.pidfd_open(supervisor)
            try:
                if os.getpgid(supervisor) != pid or runtime_test_proof.process_cgroup(supervisor) != group:
                    raise ValueError("The test supervisor is outside its module scope")
                _ = state.parent.send(proof)
                self._state = _RunningContainer(events, descriptor)
            except BaseException:
                os.close(descriptor)
                raise

    def terminate(self) -> None:
        """Give the supervisor time to clean up before the scope stops."""
        state = self._state
        if isinstance(state, _RunningContainer):
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(state.supervisor, signal.SIGTERM)

    def finish(self, seconds: float) -> None:
        state = self._state
        if isinstance(state, _StoppedContainer):
            return
        self._state = _ScopeCleanup()
        if isinstance(state, _RunningContainer):
            try:
                stop_scope(self.unit, seconds, state.events)
            finally:
                os.close(state.supervisor)
        else:
            if isinstance(state, _PreparingContainer):
                state.resources.close()
            stop_scope(self.unit, seconds)
        self._state = _StoppedContainer()


@final
class StateFolderCanary(unittest.TestCase):
    def test_refuse_alternate_overlapping_the_installed_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed = root / ".claude"
            checkout = root / "copy"
            alternates = checkout / ".git/objects/info/alternates"
            alternates.parent.mkdir(parents=True)
            for store in (installed / ".git/hooks", installed / ".git/objects/pack", installed.parent):
                with self.subTest(store=store):
                    store.mkdir(parents=True, exist_ok=True)
                    _ = alternates.write_text(f"{store}\n", encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "a Git alternate overlaps a protected folder"):
                        _ = _git_mounts(checkout, installed, root / "state")

    def test_refuse_unverified_container_sender(self) -> None:
        if sys.platform != "linux":
            self.skipTest("requires Linux process credentials")
        gate_source = Path(__file__).resolve().parents[1] / "production/gate.py"
        proof = runtime_test_proof
        launcher = os.getpid()
        parent = launcher + 1
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with (sender, receiver, gate_source.open("rb") as source,
              patch.object(proof, "_parent_and_session", return_value=(parent, launcher)),
              patch.object(proof, "_remember_gate", return_value=True),
              patch.object(os, "getppid", return_value=launcher)):
            environment = {"GATE_PARENT_PID": str(parent),
                           proof.GATE_CONTAINER_PROOF_FD: str(receiver.fileno()),
                           proof.GATE_PARENT_SOURCE_FD: str(source.fileno())}
            executable = Path(sys.executable).stat()
            source_status = os.fstat(source.fileno())
            fields = (launcher, executable.st_dev, executable.st_ino, source_status.st_dev, source_status.st_ino)
            _ = sender.send(" ".join(map(str, fields)).encode("ascii"))
            with patch.dict(os.environ, environment):
                self.assertIsInstance(proof.gate_parent(), proof.UnverifiedGateParent)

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
        if sys.platform != "linux" or conf.local_host_key_name() != "natedev":
            self.skipTest("requires the natedev Linux container route")
        if not all(shutil.which(program) for program in ("bwrap", "systemd-run", "systemctl")):
            self.skipTest("requires Bubblewrap and a systemd user manager")
        try:
            manager = subprocess.run(["systemctl", "--user", "show", "--property=Version", "--value"],
                                     capture_output=True, check=False, timeout=5)
        except subprocess.TimeoutExpired:
            self.skipTest("requires a responsive systemd user manager")
        if manager.returncode or not manager.stdout.strip():
            self.skipTest("requires a systemd user manager")
        source = Path(__file__).resolve().parents[2]
        command = [str(source / "scripts/lib/py"), "-c", _GATE_FIXTURE, _PROBE, _OTHER_LAUNCHER]
        result = process_supervisor.run(command, cwd=source, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stdout.splitlines(), [
            "linked checkout refused",
            "scope active with BUILDLOG_SCOPE=0",
            "verified",
            "local and borrowed Git objects read from both checkout paths",
            "no Git files copied",
            "scope empty",
            "refused",
        ])


_PROBE = """
import os
from pathlib import Path
import subprocess
import sys

source, home, checkout, attempt = map(Path, sys.argv[1:])
sys.path.insert(0, str(source))
from scripts.lib.python_startup.runtime_test_proof import VerifiedContainerGateParent, gate_parent, process_cgroup

from scripts.lib.test_container import _SCOPE_PATTERN

assert os.environ["BUILDLOG_SCOPE"] == "0"
assert _SCOPE_PATTERN.fullmatch(Path(process_cgroup(os.getpid())).name)
print("scope active with BUILDLOG_SCOPE=0", flush=True)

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
assert os.statvfs(installed / ".git/objects").f_flag & os.ST_RDONLY
assert os.statvfs(home.parent / "seed/.git/objects").f_flag & os.ST_RDONLY
assert not (installed / ".git/hooks/host-only").exists()
(state / "witness").write_text("private")
for path in (installed, checkout):
    output = subprocess.check_output(["git", "-C", str(path), "show", "HEAD:fixture"], text=True)
    assert output == "local Git object"
    output = subprocess.check_output(["git", "-C", str(path), "show", "HEAD^:fixture"], text=True)
    assert output == "shared Git object"
print("local and borrowed Git objects read from both checkout paths", flush=True)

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
    seed = root / "seed"
    environment = {**fixture_git_environment(root), "BUILDLOG_SCOPE": "0"}
    def git(*words, cwd):
        return subprocess.check_output(
            ["git", *words], cwd=cwd, env=environment, stderr=subprocess.PIPE, text=True)
    git("init", str(seed), cwd=root)
    (seed / "fixture").write_text("shared Git object")
    git("add", "fixture", cwd=seed)
    git("commit", "-m", "Add fixture", cwd=seed)
    git("clone", "--shared", str(seed), str(installed), cwd=root)
    (installed / ".git/hooks/host-only").touch()
    git("clone", "--shared", str(installed), str(checkout), cwd=root)
    (checkout / "fixture").write_text("local Git object")
    git("commit", "-am", "Change fixture", cwd=checkout)
    (checkout / "scripts").symlink_to(source / "scripts", target_is_directory=True)
    assert (checkout / ".git/objects/info/alternates").is_file()
    borrowed = git("rev-parse", "HEAD^:fixture", cwd=checkout).strip()
    object_name = Path(".git/objects") / borrowed[:2] / borrowed[2:]
    assert (seed / object_name).is_file()
    assert not (installed / object_name).exists()
    assert not (checkout / object_name).exists()

    path = checkout / "scripts/lib/test_container.py"
    attempt = root / "attempt"
    attempt.mkdir()
    log = attempt / "output.log"
    linked = root / "linked"
    git("worktree", "add", "--detach", str(linked), cwd=installed)
    command = [sys.executable, "-I", "-S", "-c", sys.argv[1],
               str(source), str(home), str(checkout), str(attempt)]
    with patch.object(test_container, "_account_home", return_value=home):
        try:
            test_container._container_argv("bwrap", command, linked, attempt, -1)
        except ValueError as error:
            assert str(error) == f"{linked}: the test container requires a checkout with its own .git directory"
            print("linked checkout refused")
        else:
            raise AssertionError("The container accepted a linked checkout")
        before = set(root.rglob("*"))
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
        assert set(root.rglob("*")) - before == {
            log, attempt / "state", attempt / "state/witness", attempt / "descendant.lock",
        }
        print("no Git files copied")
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
