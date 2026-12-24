"""Prepare the mount namespace for a natedev test module."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from errno import ENODEV, ENOENT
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
from scripts.lib.socket_test_support import descriptor_socket_path


def _alternate_mounts(objects: Path, installed: Path, live_state: Path) -> list[str]:
    """Mount borrowed object stores read-only at the paths Git uses."""
    if not os.path.lexists(objects / "info/alternates"):
        return []
    missing: set[Path] = set()
    deadline = time.monotonic() + build_folders.repository_git_timeout()
    stores, _, unreadable = git_files.object_stores(objects, {}, deadline, on_missing_alternate=missing.add)
    if unreadable:
        raise ValueError(f"{objects}: {unreadable}")
    installed_objects = installed / ".git/objects"
    stores.discard(objects)
    alternates = sorted(stores - missing)
    for store in sorted(stores):
        if (live_state.is_relative_to(store) or store.is_relative_to(live_state)
                or (store != installed_objects
                    and (store.is_relative_to(installed) or installed.is_relative_to(store)))):
            raise ValueError(f"{store}: a Git alternate overlaps a protected folder")
    for store in alternates:
        if store.name != "objects" or not store.is_dir() or not (store.parent / "HEAD").is_file():
            raise ValueError(f"{store}: a Git alternate must name a repository objects folder")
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


def _git_mounts(checkout: Path, installed: Path, live_state: Path, run_folder: Path) -> list[str]:
    installed_source = installed.resolve()
    live_state = live_state.resolve()
    dot_git = checkout / ".git"
    if dot_git.is_dir() and not dot_git.is_symlink() and not os.path.lexists(dot_git / "commondir"):
        return _alternate_mounts(dot_git / "objects", installed_source, live_state)
    if dot_git.is_symlink() or not dot_git.is_file():
        raise ValueError(f"{checkout}: the test container requires a Git checkout")

    linked = git_files.at(checkout)
    common = linked.common_dir
    if linked.git_dir.parent != common / "worktrees":
        raise ValueError(f"{checkout}: invalid linked worktree registration")
    if common == installed_source / ".git":
        # The checkout mount hides the original path of the shared Git directory.
        if ((linked.git_dir / "commondir").read_text().strip() != "../.."
                or os.path.lexists(common / "objects/info/alternates")):
            raise ValueError(f"{checkout}: cannot relocate the linked worktree's shared Git directory")
        registration = run_folder / "git" / linked.git_dir.relative_to(common)
        registration_root = run_folder / "git"
        registration_root.mkdir()
        alternates: list[str] = []
    else:
        if any(common.is_relative_to(root) or root.is_relative_to(common)
               for root in (checkout, installed_source, live_state, run_folder)):
            raise ValueError(f"{common}: the shared Git directory overlaps a protected folder")
        registration = linked.git_dir
        registration_root = common
        alternates = _alternate_mounts(common / "objects", installed_source, live_state)
    pointer = run_folder / "gitfile"
    _ = pointer.write_bytes(b"gitdir: " + os.fsencode(registration) + b"\n")
    return ["--ro-bind", str(common), str(registration_root),
            "--ro-bind", str(pointer), str(dot_git),
            "--ro-bind", str(pointer), str(installed / ".git"), *alternates]


_SCOPE_PREFIX = "claude-test-module-"
_SCOPE_PATTERN = re.compile(r"claude-test-module-[a-f0-9]{32}\.scope")
_START_SECONDS = 10
_PRIVATE_TEMP_PATHS = ("/tmp", "/var/tmp", "/dev/shm")


def _account_home() -> Path:
    return Path(getpwuid(os.getuid()).pw_dir)


def _account_runtime() -> Path:
    return Path(f"/run/user/{os.getuid()}")


def _container_argv(executable: str, argv: Sequence[str], checkout: Path, run_folder: Path,
                    ready_fd: int) -> list[str]:
    home = _account_home().resolve()
    installed = home / ".claude"
    live_state = home / ".local/state"
    checkout = checkout.resolve()
    run_folder = run_folder.resolve()
    if checkout.is_relative_to(installed.resolve()):
        raise ValueError("A test container requires a copy of the installed checkout")
    git_mounts = _git_mounts(checkout, installed, live_state, run_folder)
    state = run_folder / "state"
    state.mkdir(mode=0o700)
    runtime = _account_runtime()
    manager_sockets = (runtime / "systemd/private", runtime / "bus")
    hidden_paths = tuple(path for path in ("/build", "/session", "/run/fcp-server", "/run/nvidia-xdriver")
                         if os.path.isdir(path))
    # Make the private mounts first. Restore the checkout and attempt at their original paths.
    return [
        executable, "--die-with-parent", "--unshare-ipc", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
        *(word for path in _PRIVATE_TEMP_PATHS for word in ("--tmpfs", path, "--chmod", "1777", path)),
        "--mqueue", "/dev/mqueue",
        *(word for path in hidden_paths for word in ("--tmpfs", path)),
        "--tmpfs", "/run/user",
        "--tmpfs", str(home), "--chmod", "0700", str(home),
        "--dir", str(runtime), "--chmod", "0700", str(runtime),
        *(word for path in manager_sockets if not path.is_symlink() and path.is_socket()
          for word in ("--ro-bind-try", str(path), str(path))),
        *(word for name in (".cache", ".config", ".local/share", ".local/bin", ".cargo", ".rustup")
          for word in ("--dir", str(home / name))),
        *(word for name in (".cargo/bin", ".rustup/toolchains", ".nix-profile")
          for word in ("--ro-bind-try", str(home / name), str(home / name))),
        "--ro-bind", str(checkout), str(checkout), "--ro-bind", str(checkout), str(installed),
        "--bind", str(run_folder), str(run_folder), "--bind", str(state), str(live_state),
        *git_mounts,
        *(("--remount-ro", "/build") if "/build" in hidden_paths else ()),
        "--setenv", "HOME", str(home), "--setenv", "XDG_CACHE_HOME", str(home / ".cache"),
        "--setenv", "XDG_CONFIG_HOME", str(home / ".config"), "--setenv", "XDG_DATA_HOME", str(home / ".local/share"),
        "--setenv", "XDG_STATE_HOME", str(state), "--setenv", "XDG_RUNTIME_DIR", str(runtime),
        "--setenv", "CARGO_HOME", str(home / ".cargo"), "--setenv", "RUSTUP_HOME", str(home / ".rustup"),
        "--unsetenv", "DBUS_SESSION_BUS_ADDRESS", "--unsetenv", "SSH_AUTH_SOCK",
        "--chdir", str(checkout), "--info-fd", str(ready_fd), "--", *argv,
    ]


def _scope_events(group: str, unit: str) -> Path:
    path = Path(group)
    if not path.is_absolute() or path.name != unit or ".." in path.parts:
        raise ValueError(f"{unit}: invalid module scope {group!r}")
    return process_stop.SYSTEM_CGROUP_ROOT / path.relative_to("/") / "cgroup.events"


def _scope_empty(events: Path) -> bool:
    try:
        lines = events.read_bytes().splitlines()
    except OSError as error:
        # Scope removal can deactivate the file before the path disappears.
        if error.errno in (ENODEV, ENOENT):
            return True
        raise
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
    try:
        source = events.open("rb")
    except OSError as error:
        if error.errno in (ENODEV, ENOENT):
            return
        raise
    with source:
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
            deadline = time.monotonic() + _START_SECONDS
            data = bytearray()
            # Bubblewrap closes the info descriptor after it writes the JSON.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([state.ready], [], [], remaining)[0]:
                    raise TimeoutError("The test container did not report that it started")
                chunk = state.ready.read(4096)
                if not chunk:
                    break
                data.extend(chunk)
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
    def test_stop_scope_accepts_removal_during_the_events_read_or_open(self) -> None:
        events = Path("fixture.scope/cgroup.events")
        unit = f"{_SCOPE_PREFIX}{'0' * 32}.scope"
        removed = OSError(ENODEV, "The scope was removed")
        with patch.object(Path, "read_bytes", side_effect=removed), patch.object(subprocess, "run") as kill:
            stop_scope(unit, 1, events)
            kill.assert_not_called()
        with (patch.object(Path, "read_bytes", return_value=b"populated 1\n"),
              patch.object(Path, "open", side_effect=removed), patch.object(subprocess, "run") as kill):
            stop_scope(unit, 1, events)
            kill.assert_called_once()

    def test_refuse_an_alternate_that_names_a_whole_hidden_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            hidden = home / "worktrees/objects"
            metadata = hidden / ".git"
            (metadata / "objects").mkdir(parents=True)
            _ = (metadata / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            _ = (hidden / "worktree-file").write_text("host fixture\n", encoding="utf-8")
            checkout = root / "checkout"
            alternates = checkout / ".git/objects/info/alternates"
            alternates.parent.mkdir(parents=True)
            _ = alternates.write_text(f"{hidden}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "a Git alternate must name a repository objects folder"):
                _ = _git_mounts(checkout, home / ".claude", home / ".local/state", root / "attempt")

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
                        _ = _git_mounts(checkout, installed, root / "state", root / "attempt")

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

    @unittest.skipUnless(sys.platform == "linux", "requires Linux mount namespaces")
    def test_private_mounts_use_a_fixture_home_and_checkout(self) -> None:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            self.skipTest("requires Bubblewrap")
        with tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
            root = Path(directory)
            home = root / "home"
            checkout = home / "worktrees/run"
            (checkout / ".git").mkdir(parents=True)
            fixture_paths = (".cache", ".config", ".local/share", ".local/bin", ".local/state",
                             ".claude1", ".codex", ".ssh", ".gnupg", ".1password", "session", "rust",
                             "worktrees/other", ".cargo/bin", ".rustup/toolchains")
            for name in fixture_paths:
                folder = home / name
                folder.mkdir(parents=True)
                _ = (folder / "outside").write_text("fixture\n", encoding="utf-8")
            runtime = home / "runtime"
            (runtime / "systemd").mkdir(parents=True)
            for folder in (runtime, runtime / "systemd"):
                (folder / "outside").touch()
            manager_sockets = (runtime / "systemd/private", runtime / "bus")
            for path in manager_sockets:
                listener = resources.enter_context(socket.socket(socket.AF_UNIX))
                descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    listener.bind(descriptor_socket_path(descriptor, path.name))
                finally:
                    os.close(descriptor)
            ipc = str(Path("/proc/self/ns/ipc").stat().st_ino)
            prepare_ns: list[int] = []
            with (patch.object(sys.modules[__name__], "_account_home", return_value=home),
                  patch.object(sys.modules[__name__], "_account_runtime", return_value=runtime)):
                for index in range(7):
                    folder = root / f"prepare-{index}"
                    folder.mkdir()
                    started = time.thread_time_ns()
                    _ = _container_argv(bwrap, (), checkout, folder, 2)
                    prepare_ns.append(time.thread_time_ns() - started)
            self.assertLess(sorted(prepare_ns)[3], 1_000_000, f"Mount preparation CPU time in ns: {prepare_ns}")
            attempt = root / "attempt"
            attempt.mkdir()
            probe = [sys.executable, "-I", "-S", "-c", _PRIVATE_MOUNTS_PROBE, str(checkout), str(attempt), ipc,
                     *_PRIVATE_TEMP_PATHS]
            with (patch.object(sys.modules[__name__], "_account_home", return_value=home),
                  patch.object(sys.modules[__name__], "_account_runtime", return_value=runtime)):
                command = _container_argv(bwrap, probe, checkout, attempt, 2)
            result = process_supervisor.run(command, cwd=checkout, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual((attempt / "state/inside").read_text(encoding="utf-8"), "private\n")
            for name in fixture_paths:
                self.assertEqual(list((home / name).iterdir()), [home / name / "outside"])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux pid descriptors")
    def test_confirm_reads_a_split_start_message(self) -> None:
        with (ExitStack() as resources,
              patch.object(shutil, "which", return_value=sys.executable),
              patch(f"{__name__}._container_argv", return_value=[]),
              patch(f"{__name__}.stop_scope"),
              patch.object(runtime_test_proof, "container_parent_proof", return_value=b"fixture proof")):
            launch = ContainerLaunch((), Path.cwd(), Path.cwd(), {}, (), resources)
            _ = resources.callback(launch.finish, _START_SECONDS)
            proof_fd, info_fd = launch.descriptors
            writer = resources.enter_context(os.fdopen(os.dup(info_fd), "wb", buffering=0))
            receiver = resources.enter_context(socket.socket(fileno=os.dup(proof_fd)))
            receiver.settimeout(_START_SECONDS)
            _ = writer.write(f'{{\n    "child-pid": {os.getpid()}'.encode("ascii"))
            wait_for_ready = select.select
            first_read = True

            def ready(readers: list[BinaryIO], writers: list[BinaryIO], errors: list[BinaryIO],
                      seconds: float) -> tuple[list[BinaryIO], list[BinaryIO], list[BinaryIO]]:
                nonlocal first_read
                # Release the second part when the reader asks for more data.
                if not first_read and not writer.closed:
                    _ = writer.write(b',\n    "mount-namespace": 1\n}\n')
                    writer.close()
                first_read = False
                return wait_for_ready(readers, writers, errors, seconds)

            with (patch.object(select, "select", side_effect=ready),
                  patch.object(runtime_test_proof, "process_cgroup", return_value=f"/{launch.unit}")):
                launch.confirm(os.getpgrp(), 0)
            self.assertEqual(receiver.recv(256), b"fixture proof")

    def test_gate_parent_through_bwrap(self) -> None:
        if sys.platform != "linux" or not os.environ.get("GATE_CONTROLLER_INPUTS"):
            self.skipTest("requires the AWS gate fixture user manager")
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
            "scope active with BUILDLOG_SCOPE=0",
            "verified",
            "local and borrowed Git objects read from both checkout paths",
            "no Git files copied",
            "scope empty",
            "scope active with BUILDLOG_SCOPE=0",
            "verified",
            "linked checkout Git metadata is read-only",
            "local and borrowed Git objects read from both checkout paths",
            "no Git files copied",
            "scope empty",
            "refused",
        ])

    def test_recovery_finishes_other_steps_when_a_scope_stop_fails(self) -> None:
        source = Path(__file__).resolve().parents[2]
        command = [str(source / "scripts/lib/py"), "-c", _RECOVERY_FIXTURE]
        result = process_supervisor.run(command, cwd=source, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


_PRIVATE_MOUNTS_PROBE = """
import os
from pathlib import Path
import sys

checkout, attempt = map(Path, sys.argv[1:3])
home = Path.home()
assert Path.cwd() == checkout
assert (home / ".claude").samefile(checkout)
for folder in (checkout, home / ".claude", home / ".cargo/bin", home / ".rustup/toolchains"):
    assert os.statvfs(folder).f_flag & os.ST_RDONLY, folder
for name in (".claude1", ".codex", ".ssh", ".gnupg", ".1password", "session", "rust", "worktrees/other"):
    assert not (home / name).exists(), name
for name in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
    folder = Path(os.environ[name])
    assert not (folder / "outside").exists(), name
    (folder / "inside").write_text("private\\n")
for name in sys.argv[4:]:
    (Path(name) / "inside").write_text("private\\n")
assert Path("/proc/self/ns/ipc").stat().st_ino != int(sys.argv[3])
assert Path("/dev/mqueue").is_mount()
assert "DBUS_SESSION_BUS_ADDRESS" not in os.environ
runtime = Path(os.environ["XDG_RUNTIME_DIR"])
assert (runtime / "systemd/private").is_socket()
assert (runtime / "bus").is_socket()
assert not (runtime / "systemd/outside").exists()
assert (home / ".local/state").samefile(attempt / "state")
if Path("/build").exists():
    assert os.statvfs("/build").f_flag & os.ST_RDONLY
assert not os.statvfs(attempt).f_flag & os.ST_RDONLY
"""


_RECOVERY_FIXTURE = """
from contextlib import nullcontext
import json
import os
from pathlib import Path
import signal
import tempfile
from unittest.mock import patch

from scripts.lib import test_container
from scripts.lib.process_start import Gone
from scripts.production import gate

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    fifo = root / "tokens"
    os.mkfifo(fifo)
    with open(fifo, "r+b", buffering=0, opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK)) as pool:
        status = os.fstat(pool.fileno())
        token = gate.HeldGateToken(str(fifo), status.st_dev, status.st_ino, b"t".hex())
        recovery = gate.GateRecovery(root / "record.json", str(root), 5_000_001, "owner",
                                     groups={5_000_002: "group"}, tokens=[token], rollback="base",
                                     container_scopes={"held.scope": str(root), "empty.scope": str(root)})
        recovery.save()

        def stop_scope(unit, _seconds):
            if unit == "held.scope":
                raise OSError("scope still populated")

        with ((root / "operation.lock").open("wb") as operation,
              patch.object(test_container, "stop_scope", side_effect=stop_scope) as stop,
              patch.object(gate, "process_start", return_value=Gone()),
              patch.object(gate.process_group, "send_process_group", side_effect=ProcessLookupError) as send,
              patch.object(gate, "gate_operation_lock", return_value=nullcontext(operation.fileno())),
              patch.object(gate.scratch, "copy_lock", return_value=nullcontext()),
              patch.object(gate, "rollback_merge") as rollback):
            try:
                recovery.recover()
            except gate.GateRefused as error:
                assert str(error) == "cannot stop module scope held.scope: scope still populated", error
            else:
                raise AssertionError("Recovery lost the scope failure")
            assert [call.args[0] for call in stop.call_args_list] == ["held.scope", "empty.scope"]
            send.assert_called_once_with(5_000_002, signal.SIGTERM)
            rollback.assert_called_once_with(root, "base", checkpoint="", recorded_merge="", recovery=recovery)
        assert pool.read(1) == b"t"
        saved = json.loads(recovery.path.read_text())
        assert saved["container_scopes"] == {"held.scope": str(root)}
        assert saved["groups"] == {} and saved["tokens"] == [] and saved["rollback"] == ""
        assert not saved["finished"]
        with patch.object(test_container, "stop_scope"):
            recovery.recover()
        assert pool.read(1) is None
        assert not recovery.path.exists()
"""


_PROBE = """
import os
from pathlib import Path
import re
import subprocess
import sys

home, checkout, attempt = map(Path, sys.argv[1:4])
sys.path.insert(0, str(checkout))
from scripts.lib.python_startup.runtime_test_proof import VerifiedContainerGateParent, gate_parent, process_cgroup

assert os.environ["BUILDLOG_SCOPE"] == "0"
assert re.fullmatch(sys.argv[4], Path(process_cgroup(os.getpid())).name)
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
if (checkout / ".git").is_file():
    for path in (installed, checkout):
        common = Path(subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip())
        assert common == attempt / "git", common
        for name in ("config", "hooks", "objects"):
            assert os.statvfs(common / name).f_flag & os.ST_RDONLY, name
    print("linked checkout Git metadata is read-only", flush=True)
else:
    assert os.statvfs(installed / ".git/objects").f_flag & os.ST_RDONLY
    seed = home / "worktrees/seed"
    assert os.statvfs(seed / ".git/objects").f_flag & os.ST_RDONLY
    assert not (seed / "fixture").exists()
    assert not (seed / ".git/config").exists()
    assert not (seed / ".git/hooks/host-only").exists()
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

info_fd = int(sys.argv[1])
reader, writer = os.pipe()
if os.fork() == 0:
    os.close(info_fd)
    os.close(reader)
    os.write(writer, b"ready")
    os.close(writer)
    select.select([], [], [], 30)
    os._exit(0)
os.close(writer)
assert os.read(reader, 5) == b"ready"
os.write(info_fd, b'{}')
os.close(info_fd)
select.select([], [], [], 30)
"""

_GATE_FIXTURE = """
import fcntl
from pathlib import Path
import shutil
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
    seed = home / "worktrees/seed"
    seed.parent.mkdir()
    environment = {**fixture_git_environment(root), "BUILDLOG_SCOPE": "0"}
    def git(*words, cwd):
        return subprocess.check_output(
            ["git", *words], cwd=cwd, env=environment, stderr=subprocess.PIPE, text=True)
    git("init", str(seed), cwd=root)
    (seed / "fixture").write_text("shared Git object")
    git("add", "fixture", cwd=seed)
    git("commit", "-m", "Add fixture", cwd=seed)
    (seed / ".git/hooks/host-only").touch()
    git("clone", "--shared", str(seed), str(installed), cwd=root)
    (installed / ".git/hooks/host-only").touch()
    git("clone", "--shared", str(installed), str(checkout), cwd=root)
    (checkout / "fixture").write_text("local Git object")
    git("commit", "-am", "Change fixture", cwd=checkout)
    assert (checkout / ".git/objects/info/alternates").is_file()
    borrowed = git("rev-parse", "HEAD^:fixture", cwd=checkout).strip()
    object_name = Path(".git/objects") / borrowed[:2] / borrowed[2:]
    assert (seed / object_name).is_file()
    assert not (installed / object_name).exists()
    assert not (checkout / object_name).exists()

    linked = root / "linked"
    linked_home = root / "linked-home"
    linked_state = linked_home / ".local/state"
    linked_state.mkdir(parents=True)
    (linked_state / "outside").write_text("host fixture")
    git("clone", "--no-local", str(checkout), str(linked_home / ".claude"), cwd=root)
    git("worktree", "add", "--detach", str(linked), cwd=linked_home / ".claude")
    for tree, account in ((checkout, home), (linked, linked_home)):
        proof = Path("scripts/lib/python_startup/runtime_test_proof.py")
        (tree / proof).parent.mkdir(parents=True)
        shutil.copyfile(source / proof, tree / proof)
        path = tree / "scripts/lib/test_container.py"
        attempt = root / f"attempt-{tree.name}"
        attempt.mkdir()
        log = attempt / "output.log"
        command = [sys.executable, "-I", "-S", "-c", sys.argv[1],
                   str(account), str(tree), str(attempt), test_container._SCOPE_PATTERN.pattern]
        with (patch.object(test_container, "_account_home", return_value=account),
              patch.object(gate, "python_shim", return_value=Path(sys.executable))):
            before = set(root.rglob("*"))
            job = gate.start_gate_job("lib", path, command, tree, environment, log, container=True)
            try:
                status = job.process.wait(timeout=20)
            finally:
                gate.kill_job_group(job)
                job.output.close()
            print(log.read_text(), end="")
            assert status == 0
            assert (attempt / "state/witness").read_text() == "private"
            assert [path.name for path in (account / ".local/state").iterdir()] == ["outside"]
            created = {log, attempt / "state", attempt / "state/witness", attempt / "descendant.lock"}
            if tree == linked:
                created.update((attempt / "git", attempt / "gitfile"))
                assert (attempt / "git").is_dir() and not list((attempt / "git").iterdir())
            assert set(root.rglob("*")) - before == created
            print("no Git files copied")
            with (attempt / "descendant.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print("scope empty")

    def other_launcher(_expected, _argv, _checkout, _attempt, ready):
        return [sys.executable, "-I", "-S", "-c", sys.argv[2], str(ready)]
    with (patch.object(test_container, "_container_argv", other_launcher),
          patch.object(gate, "python_shim", return_value=Path(sys.executable))):
        try:
            job = gate.start_gate_job("lib", path, command, tree, environment, log, container=True)
        except ValueError as error:
            assert str(error) == "The test container has a different executable", error
            print("refused")
        else:
            gate.kill_job_group(job)
            job.output.close()
            raise AssertionError("The gate accepted a different launcher")
"""
