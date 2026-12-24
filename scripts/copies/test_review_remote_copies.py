"""Check remote copy removal, admission and recovery through their entry points."""
from __future__ import annotations

from scripts.copies import remote_copy_records
from scripts.lib.process_supervisor import launch as launch_process
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
import fcntl
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Event
import time
from typing import ClassVar, TextIO, cast, final, override
import unittest
from unittest import mock

from scripts.agents import worker_lifecycle
from scripts.build_hold.owning_session import NoOwningSession
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.copies.copies_test_support import activate_fixture_receive, mirror_arguments, publish_mirror
from scripts.copies.remote_test_support import local_remote_transport, own_cgroup_process_scan, warm_claim_servers
from scripts.lint import sweep, tmp_sweep
from scripts.lib import build_folders, conf, copy_record, file_lock, scratch
from scripts.lib import process_start as process_identity
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.fork_command_test_support import shell_request
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture, write_private_build_roots
from scripts.mac_test import eligibility, offload, offload_folder_record
from scripts.mac_test import mac_test, claim_state
from scripts.mac_test import floor_claims
from scripts.build_targets import target_config
from scripts.production.cli_fixture import ImmutableGitSeed


RECEIVER_CLOCK = """
import os, runpy, socket, sys, time
from pathlib import Path
socket.gethostname = lambda: 'mirror-host'
from scripts.mac_test import floor_claims

case = Path(os.environ["REMOVAL_CASE"]).name
advance = int(os.environ["REMOVAL_ADVANCE_SECONDS"])
clock = time.monotonic
read = floor_claims.claim_reader_reply

def timed_read(command, deadline):
    # Advance only the receiver clock. The caller and all children keep real time.
    remote = command[0] == "ssh"
    if case in ("partial", "exit") and not remote:
        time.monotonic = lambda: clock() + advance
    result = read(command, deadline)
    if case == "combined" and not remote:
        time.monotonic = lambda: clock() + advance
    if remote and case in ("record", "receipt"):
        time.monotonic = lambda: clock() + advance
    return result

floor_claims.claim_reader_reply = timed_read
"""


# Use the private checkout so the receiver starts the fixture readers and sees no sender patches.
RECEIVER_SERVER = """
import os, socket, sys
from pathlib import Path
socket.gethostname = lambda: "mirror-host"
del os.environ["STAFF_FILE"]
# Let the real claim and receipt readers reuse bytecode in this private checkout.
no_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = False
from scripts.lib.fork_command_test_support import serve_commands
from scripts.lib.fork_test_support import forked_main
from scripts.copies import copies
from scripts.mac_test import floor_claims, mac_test
from scripts.production import staff
from scripts.build_queue import admission_records
from scripts.lib import build_folders, scratch
from scripts.agents import worker_lifecycle
from scripts.lint import tmp_sweep
sys.dont_write_bytecode = no_bytecode
checkout = Path.cwd()

def receive():
    (Path(os.environ["REMOVAL_CASE"]) / "receiver.pid").write_text(str(os.getpid()))
    os.environ["REMOVAL_RECEIVER"] = "1"
    del os.environ["STAFF_FILE"]
    os.chdir(checkout)
    exec(clock, {})
    return copies.main()

def run(argv, folder, environment, timeout):
    return forked_main(receive, argv, environment, folder, timeout=timeout)

clock = sys.argv[2]
with socket.socket(fileno=int(sys.argv[1])) as server:
    serve_commands(server, run)
"""


@contextmanager
def fork_removal_receivers(launcher: Path) -> Generator[None]:
    """Keep the fixture SSH shell and the real reader processes for each receiver."""
    checkout = launcher.resolve().parents[2]
    server, client = socket.socketpair()
    with server, client:
        fd = client.fileno()
        reader = launcher.with_name("py-reader")
        _ = launcher.rename(reader)
        _ = launcher.write_text(f"""#!/bin/bash
set -eu
[[ "$1" == */copies.py && "$2" == mirror-remove ]] || exec {shlex.quote(str(reader))} "$@"
{shell_request(fd)}""")
        launcher.chmod(0o755)
        run = cast(Callable[..., subprocess.CompletedProcess[bytes]], subprocess.run)

        def pass_socket(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "ssh" and " mirror-remove " in argv[-1]:
                options["pass_fds"] = (fd,)
            return run(argv, **options)

        with subprocess.Popen([sys.executable, "-S", "-c", RECEIVER_SERVER, str(server.fileno()), RECEIVER_CLOCK],
                              cwd=checkout, pass_fds=(server.fileno(),)) as process:
            server.close()
            try:
                with mock.patch.object(subprocess, "run", pass_socket):
                    yield
            finally:
                client.close()
                try:
                    _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
                if process.returncode:
                    raise RuntimeError(f"Receiver server exited with status {process.returncode}")


def removal_command(request: str) -> tuple[dict[str, str], list[str]]:
    assignment, _, _, *arguments = shlex.split(request)
    key, value = assignment.split("=", 1)
    return {key: value}, arguments


@contextmanager
def interrupt_descriptor_removal(moment: str, payload: str) -> Generator[None]:
    operation, name = ("rmdir", payload) if moment == "payload" else ("unlink", floor_claims.MIRROR_RECORD)
    remove = os.rmdir if operation == "rmdir" else os.unlink

    def remove_then_stop(path: str | Path, *, dir_fd: int | None = None) -> None:
        remove(path, dir_fd=dir_fd)
        if dir_fd is not None and path == name:
            raise InterruptedError("removal stopped")

    with mock.patch.object(os, operation, side_effect=remove_then_stop):
        yield


@final
class RemoteEntryTests(unittest.TestCase):
    case_root: ClassVar[Path]
    case_seed: ClassVar[Path]
    case_environment: ClassVar[Mapping[str, str]]
    interruption_root: ClassVar[Path]
    interruption_seeds: ClassVar[dict[tuple[str, str], Path]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.case_root = root / "case"
        cls.case_seed = root / "case-seed"
        cls.interruption_root = root / "interruptions"
        cls.interruption_seeds = {}
        cls.case_root.mkdir(mode=0o700)
        # The transport sets paths once. Each test restores files and resets its environment.
        cls.enterClassContext(local_remote_transport(cls.case_root))
        _ = ImmutableGitSeed.create(cls.case_root, "main", "Copy Tests", "copy@example.invalid",
                                    {"Cargo.toml": "[workspace]\n", "source.txt": "content\n"})
        cls.case_environment = private_copy_config(cls.case_root).environment
        registry = Path(cls.case_environment["CONF_DIR"]) / "build_targets.conf"
        _ = write_config_fixture(registry, "lanes.mac.origin=1\n")
        # These tests cover the per-unit Mac mirrors, so the Mac keeps the per-unit build folder form.
        settings = Path(cls.case_environment["CONF_DIR"]) / "build_folders.conf"
        text = settings.read_text()
        assert text.count("\nforms.build.mac=per-repository\n") == 1, text
        _ = settings.write_text(text.replace("\nforms.build.mac=per-repository\n", "\nforms.build.mac=per-unit\n"))
        _ = cls.case_root.rename(cls.case_seed)

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.source = Path()
        self.mirror = Path()

    @override
    def setUp(self) -> None:
        self.root = self.case_root
        self.root.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.root)
        _ = subprocess.run(["cp", "-a", "--", f"{self.case_seed}/.", str(self.root)], check=True)
        self.enterContext(mock.patch.dict(os.environ, {
            **self.case_environment,
            "BUILD_TARGETS_STATE_DIR": str(self.root / "build-targets"),
        }))
        self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.enterContext(warm_claim_servers())
        self.enterContext(own_cgroup_process_scan())
        _ = self.enterContext(mock.patch("scripts.mac_test.offload", offload))
        self.source = self.root / "checkout"
        _ = copies.git(self.source, "update-index", "--refresh")
        self.mirror = self.root / "mirrors/repository"
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\nsweep_floor_roots=/tmp ~/rust ~/mirrors\n")
        _ = activate_fixture_receive(self.root)

    def mirror_record(self, owner: str = "alpha", path: Path | None = None) -> remote_copy_records.RemoteMirror:
        return remote_copy_records.RemoteMirror(owner, copies.SelectedRepository("repository"), "host",
                                   str(self.mirror if path is None else path), "holder-session")

    def test_legacy_mirror_removal_respects_the_shared_floor_lease(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        self.assertEqual(self.mirror.parent, Path.home() / "mirrors")
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        args = mirror_arguments(mirror, "mirror-remove")
        with (build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED),
              self.assertRaisesRegex(copies.CopyError, "busy")):
            _ = copies.mirror_remove(args)
        self.assertTrue(self.mirror.is_dir())
        self.assertEqual(copies.mirror_remove(args), 0)
        self.assertFalse(self.mirror.exists())

    def test_direct_mac_receive_recovers_a_pending_removal_under_its_own_hold(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        original = self.mirror_record()
        self.assertEqual(publish_mirror(original), 0)
        _ = (self.mirror / "old-payload").write_text("old content")
        authority = floor_claims.removal_authority_path(self.mirror)
        write_text_atomic(authority, (self.mirror / floor_claims.MIRROR_RECORD).read_text())
        receive = mirror_arguments(replace(original, owner="beta", session="beta-session"), "mirror-receive")
        # No wrapper passed a lease down, so the receiver upgrades the shared hold it took itself.
        with mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: ""}):
            self.assertEqual(copies.mirror_run(receive), 0)
        self.assertFalse(authority.exists())
        self.assertFalse((self.mirror / "old-payload").exists())

    def test_idle_removal_exempts_its_lease_and_keeps_a_busy_sibling(self) -> None:
        mine = self.mirror_record()
        other = self.mirror_record("beta", self.mirror.parent / "other")
        self.assertEqual(publish_mirror(mine), 0)
        self.assertEqual(publish_mirror(other), 0)
        with copies.remote_lease(other):
            claims = floor_claims.read_claims(TEST_HANG_GUARD_SECS)
            identity = floor_claims.MirrorIdentity(other.host, other.path)
            self.assertIn(floor_claims.HeldMirror(identity, other.session), claims.mirrors)
            self.assertTrue(claims.holds(other.path, self.mirror.parent))
            self.assertFalse(claims.holds(other.path, self.mirror.parent, exemption=identity))
            owned = floor_claims.HeldMirror(floor_claims.MirrorIdentity(mine.host, mine.path), mine.session)
            sibling = floor_claims.HeldMirror(identity, other.session)
            removal_claims = floor_claims.ClaimSnapshot(frozenset(), (owned, sibling))
            diagnostic = self.remove_idle_mirrors("alpha", claims=removal_claims)
            self.assertFalse(self.mirror.exists(), diagnostic)
            with self.assertRaisesRegex(copies.CopyError, "other.*holder-session"):
                _ = self.remove_idle_mirrors("beta", claims=removal_claims)
        self.assertEqual(copies.owned_remote_mirrors("beta"), [other])
        self.assertTrue(Path(other.path).exists())

        checkout = copies.clone(self.source, "gate:removal-race", "task-removal")
        task_mirror = self.mirror_record(path=checkout)
        self.assertEqual(publish_mirror(task_mirror), 0)
        marker = self.root / "use-started"
        use_results: list[subprocess.CompletedProcess[str]] = []

        def use_during_removal(parent: Path) -> None:
            # Remove the lock files first, as mirror_remove does after the task folder goes.
            for path in (floor_claims.mirror_lock_path(checkout), floor_claims.record_lock_path(checkout)):
                path.unlink()
            result = subprocess.run([sys.executable, str(copies.__file__),
                "mirror-use", "--path", str(checkout), "--owner", "alpha",
                "--repository", "repository", "--session", "late-use", "--",
                sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker),
            ], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            use_results.append(result)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("busy", result.stderr)
            self.assertFalse(marker.exists())
            shutil.rmtree(parent)

        with (mock.patch.object(scratch, "save_cargo_outputs", return_value=()),
              mock.patch.object(scratch, "remove", side_effect=use_during_removal)):
            self.assertEqual(copies.mirror_remove(mirror_arguments(task_mirror, "mirror-remove")), 0)
        self.assertEqual(len(use_results), 1)
        self.assertFalse(checkout.exists())
        self.assertFalse(floor_claims.mirror_lock_path(checkout).exists())
        self.assertFalse(floor_claims.record_lock_path(checkout).exists())
        self.assertFalse(floor_claims.mirror_parent_lock_path(checkout).exists())

        replacement_tree = self.root / "replacement-parent/checkout"
        parent_lock = floor_claims.mirror_parent_lock_path(replacement_tree)
        original_flock = fcntl.flock
        replaced = False

        def replace_before_lock(descriptor: int, operation: int) -> None:
            nonlocal replaced
            if not replaced:
                self.assertEqual(os.fstat(descriptor).st_ino, parent_lock.stat().st_ino)
                result = subprocess.run([sys.executable, "-c",
                    "from pathlib import Path; import sys; "
                    + "path=Path(sys.argv[1]); path.unlink(); path.touch()", str(parent_lock)],
                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                replaced = True
            original_flock(descriptor, operation)

        with mock.patch.object(fcntl, "flock", side_effect=replace_before_lock):
            with self.assertRaisesRegex(copies.CopyError, "busy"):
                with copies.local_mirror_lease(replacement_tree, "replaced-lease"):
                    self.fail("A replaced lease must not admit a command")
        self.assertTrue(replaced)
        self.assertFalse(replacement_tree.exists())

    def test_claim_server_exits_with_stdin_open_and_releases_admission(self) -> None:
        paths = mac_test.state_paths()
        with subprocess.Popen([sys.executable, str(Path(floor_claims.__file__))],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as reader:
            self.assertIsNotNone(reader.stdin)
            self.assertIsNotNone(reader.stdout)
            assert reader.stdin is not None and reader.stdout is not None
            self.assertTrue(select.select([reader.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
            reply = cast(object, json.loads(cast(str, reader.stdout.readline())))
            self.assertEqual(reply, {"repositories": [], "mirrors": []})
            self.assertEqual(reader.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            self.assertFalse(reader.stdin.closed)
            with paths.lock.open("a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

        def print_after_release(*values: object, flush: bool = False) -> None:
            self.assertTrue(flush)
            self.assertEqual(len(values), 1)
            with paths.lock.open("a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

        with mock.patch("builtins.print", side_effect=print_after_release) as output:
            self.assertEqual(floor_claims.serve(), 0)
        output.assert_called_once()
        args = mac_test.CliArguments()
        args.pid, args.worktree, args.what = os.getpid(), str(self.source), "second admission"
        with ThreadPoolExecutor(max_workers=1) as executor:
            claims = floor_claims.read_claims(TEST_HANG_GUARD_SECS)
            self.assertFalse(claims.repositories)
            admission = executor.submit(mac_test.command_claim, args, paths, watch_claim=False)
            self.assertEqual(admission.result(timeout=TEST_HANG_GUARD_SECS), 0)
        claim, = mac_test.read_claims(paths)
        self.assertEqual(claim.record["what"], args.what)
        self.assertEqual(claim.record["worktree"], args.worktree)

    def test_removal_keeps_a_live_claim_despite_its_lease_exemption(self) -> None:
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        with mock.patch.object(mac_test, "state_paths", return_value=mac_test.StatePaths(self.root / "local-claims")):
            paths = mac_test.state_paths()
        start = process_identity.process_start(os.getpid())
        self.assertIsInstance(start, process_identity.Started)
        if not isinstance(start, process_identity.Started):
            self.fail("The test process has no start identity")
        paths.claims.mkdir(parents=True)
        record = {
            "claim_id": "live-copy-claim", "episode": "copy-episode", "attempt": "copy-attempt",
            "submitting_session": "",
            "pid": os.getpid(), "proc_start": start.start, "what": "tests", "worktree": str(self.source),
            "since": "2026-11-05T12:00:00+00:00", "repo_name": "repository", "repo_key": "",
        }
        key = "https://fixture.invalid/team/repository"
        stem = claim_state.mac_claim_stem(key)
        identity = claim_state.CleanupOnlyMacRepository(key, "repository", f"{stem}.json", stem)
        for name, fields in (
            ("repository.json", record),
            (identity.claim_file, {**record, "repo_name": "alias", "repo_key": key,
                                  "mac_repository": identity.record()}),
        ):
            with self.subTest(claim_file=name):
                path = paths.claims / name
                _ = path.write_text(json.dumps(fields))
                with self.assertRaisesRegex(copies.CopyError, "busy"):
                    self.remove_trees_through_cli("alpha")
                self.assertTrue(self.mirror.exists())
                path.unlink()

    def test_configured_symlink_parent_permits_copy_and_removal(self) -> None:
        actual = self.root / "actual"
        actual.mkdir()
        link = self.root / "linked"
        link.symlink_to(actual, target_is_directory=True)
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/linked\n")
        mirror = self.mirror_record(path=link / "repository")
        args = mirror_arguments(mirror, "mirror-receive")
        _ = args.command = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('copied')",
                        str(Path(mirror.path) / "payload")]
        copies.register_remote(mirror)
        self.assertEqual(copies.mirror_run(args), 0)
        self.assertEqual((actual / "repository/payload").read_text(), "copied")
        diagnostic = self.remove_idle_mirrors("alpha")
        self.assertFalse((actual / "repository").exists(), diagnostic)
        self.assertTrue(link.is_symlink())

    def test_mirror_removal_accepts_the_configured_scratch_link_even_after_removal(self) -> None:
        scratch_root = copy_record.root()
        tree = scratch_root / "gate-mac-gate-X"
        mirror = self.mirror_record(path=tree)
        self.assertEqual(publish_mirror(mirror), 0)
        real = scratch_root.rename(self.root / "real-scratch")
        scratch_root.symlink_to(real, target_is_directory=True)
        payload = tree / "payload"
        _ = payload.write_text("mirror")
        args = mirror_arguments(mirror, "mirror-remove")
        for present in (True, False):
            with self.subTest(present=present):
                before = set(real.iterdir())
                args.check = True
                self.assertEqual(copies.mirror_remove(args), 0)
                self.assertEqual(set(real.iterdir()), before)
                if present:
                    self.assertEqual(payload.read_text(), "mirror")
                args.check = False
                self.assertEqual(copies.mirror_remove(args), 0)
                self.assertFalse(tree.exists())
                if not present:
                    self.assertEqual(set(real.iterdir()), before)
                self.assertTrue(scratch_root.is_symlink())

    def test_mirror_receive_and_remove_refuse_an_alias_outside_the_build_root(self) -> None:
        build = build_folders.build_root()
        build.mkdir(parents=True, exist_ok=True)
        outside = self.root / "outside"
        outside.mkdir()
        alias = build / "mirror-alias"
        alias.symlink_to(outside, target_is_directory=True)
        setting = conf.path("mac_test")
        _ = write_config_fixture(setting, "mirror_root=~/outside\n")
        for operation in ("mirror-remove", "mirror-receive"):
            self.assertEqual(publish_mirror(self.mirror_record(path=outside / operation)), 0)

        _ = write_config_fixture(setting, f"mirror_root=~/{alias.relative_to(Path.home())}\n")
        for operation in ("mirror-remove", "mirror-receive"):
            real_tree = outside / operation
            payload = real_tree / "payload"
            record = real_tree / floor_claims.MIRROR_RECORD
            authority = floor_claims.removal_authority_path(real_tree)
            _ = payload.write_text("keep")
            saved = record.read_bytes()
            _ = authority.write_bytes(saved)
            for path in (alias / operation, real_tree):
                with self.subTest(operation=operation, path=path):
                    args = mirror_arguments(self.mirror_record(path=path), operation)
                    with self.assertRaisesRegex(build_folders.RemovalTreeChanged, "mirror alias leaves the build root"):
                        if operation == "mirror-remove":
                            _ = copies.mirror_remove(args)
                        else:
                            _ = copies.mirror_run(args)
                    self.assertEqual(payload.read_text(), "keep")
                    self.assertEqual(record.read_bytes(), saved)
                    self.assertEqual(authority.read_bytes(), saved)

    def test_mirror_setup_entries_keep_an_unconfigured_link_outside_build_untouched(self) -> None:
        build = build_folders.build_root()
        mirrors = build / "mirrors"
        mirrors.mkdir(parents=True)
        root = str(mirrors.relative_to(Path.home()))
        _ = write_config_fixture(conf.path("mac_test"), f"mirror_root=~/{root}\n")
        for entry, alias, relative_tree in (
            ("receive", mirrors / "receive", "new/repository"),
            ("wrapper", mirrors / "wrapper", "new/repository"),
            ("fixed", build / "repository", "mac"),
        ):
            with self.subTest(entry=entry):
                outside = self.root / entry
                outside.mkdir()
                alias.symlink_to(outside, target_is_directory=True)
                tree = alias / relative_tree
                with mock.patch.object(os, "execvp", side_effect=RuntimeError("started the command")) as start:
                    with self.assertRaises(OSError):
                        if entry == "receive":
                            _ = copies.mirror_run(mirror_arguments(self.mirror_record(path=tree), "mirror-receive"))
                        elif entry == "wrapper":
                            sweep.run_after_mac_floor_group(str(tree), ["true"])
                        else:
                            sweep.run_after_mac_floor_group(str(tree), ["rsync", "--server", "-rlpc", ".", str(tree)])
                self.assertEqual(list(outside.iterdir()), [])
                start.assert_not_called()

    def test_receive_keeps_a_replacement_parent_untouched_before_the_lease(self) -> None:
        parent = build_folders.build_root() / "mirrors"
        parent.mkdir(parents=True)
        held = parent.with_name("held")
        outside = self.root / "outside"
        outside.mkdir()
        tree = parent / "repository"
        _ = write_config_fixture(conf.path("mac_test"), f"mirror_root=~/{parent.relative_to(Path.home())}\n")
        hold = build_folders.mac_mirror_hold

        def changed_hold(path: Path, mode: build_folders.MacMirrorHold, *,
                         removal_parent: build_folders.AuthorizedRemovalParent | None = None,
                         ) -> AbstractContextManager[int | build_folders.NotInMacMirror | build_folders.MacFloorRemovalProbe]:
            if not held.exists():
                _ = parent.rename(held)
                parent.symlink_to(outside, target_is_directory=True)
            return hold(path, mode, removal_parent=removal_parent)

        with mock.patch.object(build_folders, "mac_mirror_hold", changed_hold), suppress(OSError):
            _ = copies.mirror_run(mirror_arguments(self.mirror_record(path=tree), "mirror-receive"))
        self.assertTrue(held.is_dir())
        self.assertEqual(list(outside.iterdir()), [])

    def test_rsync_receiver_keeps_a_replacement_parent_untouched_at_startup(self) -> None:
        parent = build_folders.build_root() / "mirrors"
        parent.mkdir(parents=True)
        held = parent.with_name("held")
        outside = self.root / "outside"
        outside.mkdir()
        tree = parent / "repository"
        _ = write_config_fixture(conf.path("mac_test"), f"mirror_root=~/{parent.relative_to(Path.home())}\n")
        receiver = self.root / "rsync"
        _ = receiver.write_text(f"#!{sys.executable}\n"
                                + "import sys\nfrom pathlib import Path\n"
                                + "Path(sys.argv[-1]).mkdir(exist_ok=True)\n"
                                + "(Path(sys.argv[-1]) / 'payload').touch()\n")
        receiver.chmod(0o755)
        args = mirror_arguments(self.mirror_record(path=tree), "mirror-receive")
        args.command = [str(receiver), "--server", "-rlpc", ".", str(tree)]
        run = copies.run_mirror_receiver

        def replace_before_launch(command: list[str], descriptors: tuple[int, ...],
                                  environment: dict[str, str]) -> int:
            _ = parent.rename(held)
            parent.symlink_to(outside, target_is_directory=True)
            return run(command, descriptors, environment)

        with mock.patch.object(copies, "run_mirror_receiver", replace_before_launch):
            self.assertEqual(copies.mirror_run(args), 1)
        self.assertFalse((held / "repository/payload").exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_standing_checkout_offload_records_and_removes_the_gate_owner(self) -> None:
        with copies.standing("gate-owner", self.source, copies.CommittedSource("HEAD")) as tree:
            args = offload.parser().parse_args(["run", "--repo-root", str(tree), "--call-id", "call"],
                                              namespace=offload.CliArguments())
            request = offload.request_from_arguments(args)
            self.assertEqual(request.owner, "gate-owner")
            mirror = self.mirror_record(request.owner)
            self.assertEqual(publish_mirror(mirror), 0)
        self.remove_trees_through_cli("gate-owner")
        self.assertFalse(self.mirror.exists())
        self.assertEqual(copies.owned_remote_mirrors("gate-owner"), [])

    def test_interrupted_removal_resumes_before_and_after_record_deletion(self) -> None:
        for moment in ("payload", "record"):
            with self.subTest(moment=moment):
                mirror = self.mirror_record()
                self.assertEqual(publish_mirror(mirror), 0)
                folder = self.mirror / "payload"
                folder.mkdir()
                _ = (folder / "file").write_text("data")
                args = mirror_arguments(mirror, "mirror-remove")
                with (interrupt_descriptor_removal(moment, folder.name),
                      self.assertRaisesRegex(InterruptedError, "removal stopped")):
                    _ = copies.mirror_remove(args)
                self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
                with self.assertRaisesRegex(copies.CopyError, "another owner"):
                    _ = copies.mirror_remove(mirror_arguments(replace(mirror, owner="other"), "mirror-remove"))
                diagnostic = self.remove_idle_mirrors("alpha")
                self.assertFalse(self.mirror.exists(), diagnostic)
                self.assertFalse(remote_copy_records.remote_record_path(mirror).exists(), diagnostic)

    def test_empty_owner_removes_no_remote_mirrors(self) -> None:
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        copies.remove_trees("")
        self.assertTrue(self.mirror.exists())
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [mirror])

    def test_local_session_clone_check_and_removal_use_no_ssh(self) -> None:
        build = self.root / "protected/build"
        build.mkdir(parents=True)
        settings = conf.path("build_folders")
        write_private_build_roots(settings, build)
        self.addCleanup(build.parent.chmod, build.parent.stat().st_mode)
        build.parent.chmod(0o555)
        (self.root / "session").mkdir()
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "11111111-1111-4111-8111-111111111111"}):
            tree = copies.clone(self.source, "gate:local-removal", "clone", owner="alpha",
                                repository="repository", session="clone-session", register_mirror=True)
        self.assertEqual(tree.parent, copy_record.build_root())
        mirror, = copies.owned_remote_mirrors("alpha")
        self.assertEqual(mirror.host, "localhost")
        root_link = self.root / "linked-build"
        root_link.symlink_to(build, target_is_directory=True)
        parent_link = self.root / "linked-parent"
        parent_link.symlink_to(build.parent, target_is_directory=True)
        outer = floor_claims.mirror_parent_lock_path(tree)
        self.assertEqual(outer.parent, build)
        # Hold only the outer lock so the sibling lock cannot cause the refusal.
        with outer.open("r+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            for root in (build, root_link, parent_link / build.name):
                with self.subTest(root=root):
                    write_private_build_roots(settings, root)
                    alias = root / tree.name
                    self.assertEqual(floor_claims.mirror_parent_lock_path(alias), outer)
                    args = mirror_arguments(replace(mirror, path=str(alias)), "mirror-remove")
                    with self.assertRaises(copies.MirrorClaimRefused):
                        _ = copies.mirror_remove(args)
        write_private_build_roots(settings, build)
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        read_claims = floor_claims.claim_reader_reply
        checked: list[bool] = []

        def receive(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            request, separator, _ = arguments[-1].partition("; copies_status=")
            if not separator:
                return run(arguments, **options)
            if arguments[0] == "ssh":
                return subprocess.CompletedProcess(
                    arguments, 255, "", "ssh: connect to host localhost port 22: Connection refused")
            environment, command = removal_command(request)
            checked.append("--check" in command)
            with (mock.patch.dict(os.environ, environment),
                  redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
                status = copies.main(command)
            return subprocess.CompletedProcess(arguments, status, stdout.getvalue() + f"\nrc={status}\n",
                                               stderr.getvalue())

        def read_local_claims(command: list[str], deadline: float) -> object:
            self.assertNotEqual(command[0], "ssh", "The local claim reader tried SSH.")
            return read_claims(command, deadline)

        with (mock.patch("socket.gethostname", return_value="natedev"),
              mock.patch.object(subprocess, "run", side_effect=receive),
              mock.patch.object(floor_claims, "claim_reader_reply", side_effect=read_local_claims),
              mock.patch.object(scratch, "save_cargo_outputs", return_value=())):
            with copies.hold_retirement_mirror_leases("alpha") as mirrors:
                self.assertEqual(mirrors, frozenset({mirror}))
                self.assertTrue(tree.is_dir())
            copies.remove_trees("alpha")
        self.assertEqual(checked, [True, False])
        self.assertFalse(tree.exists())
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [])

    def test_unit_owner_keeps_underscore_spelling_and_removes_only_its_mirrors(self) -> None:
        owner = copies.unit_owner("alpha_unit")
        self.assertEqual(owner, "alpha_unit-unit")
        mine = self.mirror_record(owner)
        other = self.mirror_record("beta-unit", self.mirror.parent / "other")
        self.assertEqual(publish_mirror(mine), 0)
        self.assertEqual(publish_mirror(other), 0)
        with copies.standing(owner, self.source, copies.CommittedSource("HEAD")) as tree:
            pass
        self.remove_trees_through_cli(owner)
        self.assertTrue(tree.exists())
        self.assertFalse(self.mirror.exists())
        self.assertEqual(copies.owned_remote_mirrors(owner), [])
        self.assertTrue(Path(other.path).exists())
        self.assertEqual(copies.owned_remote_mirrors("beta-unit"), [other])

    def remove_idle_mirrors(self, owner: str, *, claims: floor_claims.ClaimSnapshot | None = None) -> str:
        """Run mirror removal with private claims and real file locks."""
        snapshot = floor_claims.ClaimSnapshot(frozenset()) if claims is None else claims
        processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def remove_over_ssh(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            request, separator, _ = arguments[-1].partition("; copies_status=")
            if arguments[0] != "ssh" or not separator:
                return run(arguments, **options)
            environment, command = removal_command(request)
            self.assertEqual(command[0], "mirror-remove")
            with (mock.patch.dict(os.environ, environment),
                  mock.patch.object(floor_claims, "read_claims", return_value=snapshot),
                  mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
                  redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
                status = copies.main(command)
            return subprocess.CompletedProcess(arguments, status, stdout.getvalue() + f"\nrc={status}\n",
                                               stderr.getvalue())

        diagnostic = io.StringIO()
        with (mock.patch.object(subprocess, "run", side_effect=remove_over_ssh),
              redirect_stdout(diagnostic), redirect_stderr(diagnostic)):
            copies.remove_trees(owner)
        return diagnostic.getvalue()

    def remove_trees_through_cli(self, owner: str) -> None:
        """Run the remote removal in a child with warm imports."""
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def remote_cli(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] != "ssh" or "; copies_status=" not in arguments[-1]:
                return run(arguments, **options)
            command_text = arguments[-1].partition("; copies_status=")[0]
            environment, command = removal_command(command_text)
            timeout = cast(float, options["timeout"])

            def remove() -> int:
                os.chdir(self.root)
                with mock.patch.dict(os.environ, environment):
                    return copies.main(command)

            with ForkChildren() as children:
                try:
                    answer = children.start(remove).result(timeout=timeout)
                except TimeoutError as error:
                    raise subprocess.TimeoutExpired(arguments, timeout) from error
            return subprocess.CompletedProcess(arguments, answer.returncode,
                                               answer.stdout + f"\nrc={answer.returncode}\n", answer.stderr)

        with mock.patch.object(subprocess, "run", side_effect=remote_cli):
            copies.remove_trees(owner)

    def save_interrupted_mirror(self, mirror: remote_copy_records.RemoteMirror, key: tuple[str, str]) -> None:
        """Keep the real interrupted files as an immutable class seed."""
        seed = self.interruption_root / key[0] / key[1]
        seed.mkdir(parents=True)
        _ = shutil.copytree(Path(mirror.path), seed / "tree")
        _ = shutil.copyfile(floor_claims.removal_authority_path(Path(mirror.path)), seed / "authority")
        self.interruption_seeds[key] = seed

    def restore_interrupted_mirror(self, mirror: remote_copy_records.RemoteMirror, key: tuple[str, str]) -> Path:
        """Restore private files and register this case with its real path."""
        seed = self.interruption_seeds[key]
        tree = Path(mirror.path)
        if tree.exists():
            shutil.rmtree(tree)
        _ = shutil.copytree(seed / "tree", tree)
        authority = floor_claims.removal_authority_path(tree)
        _ = shutil.copyfile(seed / "authority", authority)
        copies.register_remote(mirror)
        return authority

    def interrupt_mirror_removal(self, mirror: remote_copy_records.RemoteMirror, moment: str) -> Path:
        key = (moment, "removal")
        if key in self.interruption_seeds:
            return self.restore_interrupted_mirror(mirror, key)
        self.assertEqual(publish_mirror(mirror), 0)
        tree = Path(mirror.path)
        payload = tree / "old-payload"
        payload.mkdir()
        _ = (payload / "file").write_text("old content")
        with (interrupt_descriptor_removal(moment, payload.name),
              self.assertRaisesRegex(InterruptedError, "removal stopped")):
            _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
        _ = (tree / "leftover").write_text("partly removed content")
        authority = tree.parent / ("." + tree.name + ".copy-removing.json")
        self.assertTrue(authority.exists())
        self.assertEqual((tree / ".copy-record.json").exists(), moment == "payload")
        self.save_interrupted_mirror(mirror, key)
        return authority

    def test_receive_keeps_removal_authority_when_the_guard_refuses(self) -> None:
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        payload = self.mirror / "old-content"
        _ = payload.write_text("keep")
        authority = floor_claims.removal_authority_path(self.mirror)
        receive = mirror_arguments(mirror, "mirror-receive")
        lock = self.mirror.with_name(self.mirror.name + ".lock")
        with lock.open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(copies.CopyError, "guarded removal refused"):
                _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
            self.assertTrue(authority.is_file())
            with self.assertRaisesRegex(copies.CopyError, "guarded removal refused"):
                _ = copies.mirror_run(receive)
        self.assertTrue(authority.is_file())
        self.assertEqual(payload.read_text(), "keep")

    def test_receive_recovers_the_mirror_left_by_sigkill_after_staging(self) -> None:
        original = self.mirror_record()
        self.assertEqual(publish_mirror(original), 0)
        tree = self.mirror
        _ = (tree / "old-payload").write_text("old content")
        authority = floor_claims.removal_authority_path(tree)
        record = tree / floor_claims.MIRROR_RECORD
        write_text_atomic(authority, record.read_text())
        receive = mirror_arguments(replace(original, owner="beta", session="beta-session"), "mirror-receive")
        rename = build_folders._rename_without_replacing  # pyright: ignore[reportPrivateUsage]

        def stop_after_staging(directory: int, source: str, destination: str) -> None:
            rename(directory, source, destination)
            if source == tree.name:
                os.kill(os.getpid(), signal.SIGKILL)

        def interrupted_receive() -> int:
            with mock.patch.object(build_folders, "_rename_without_replacing", side_effect=stop_after_staging):
                return copies.mirror_run(receive)

        with ForkChildren() as children:
            answer = children.start(interrupted_receive).result()
        self.assertEqual(answer.returncode, -signal.SIGKILL, answer.stderr)
        self.assertFalse(tree.exists())
        [staged] = [path for path in tree.parent.glob(".removing-*") if path.is_dir()]
        status = staged.stat()
        self.assertEqual((staged / "old-payload").read_text(), "old content")
        self.assertEqual(build_folders.StagedRemoval.read(floor_claims.read_mirror_record(authority)),
                         build_folders.StagedRemoval(staged.name, status.st_dev, status.st_ino))

        with staged.with_suffix(".lock").open("rb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(copies.CopyError, "the staged mirror could not be removed"):
                _ = copies.mirror_run(receive)
            self.assertFalse(tree.exists())
            self.assertTrue(authority.exists())

        self.assertEqual(copies.mirror_run(receive), 0)
        self.assertFalse(staged.exists())
        self.assertFalse(staged.with_suffix(".lock").exists())
        self.assertFalse(build_folders.lease_path(staged).exists())
        self.assertFalse(authority.exists())
        self.assertFalse((tree / "old-payload").exists())
        self.assertEqual(floor_claims.read_mirror_record(record)["owner"], original.owner)

    def test_receive_refills_interrupted_removal_before_another_owner_uses_and_removes(self) -> None:
        for moment in ("payload", "record"):
            with self.subTest(moment=moment):
                original = self.mirror_record(path=self.mirror.parent / moment)
                authority = self.interrupt_mirror_removal(original, moment)
                replacement = replace(original, owner="beta", session="beta-session")
                tree = Path(original.path)
                receive = mirror_arguments(replacement, "mirror-receive")
                receive.command = [sys.executable, "-c", """
from pathlib import Path
import sys
tree = Path(sys.argv[1])
assert not (tree / 'leftover').exists()
assert not (tree / 'old-payload').exists()
assert (tree / '.copy-session').read_text() == 'beta-session\\n'
(tree / 'source.txt').write_text('complete replacement')
""", str(tree)]
                self.assertEqual(copies.mirror_run(receive), 0)
                self.assertFalse(authority.exists())
                expected_owner = "alpha"
                self.assertEqual(json.loads((tree / ".copy-record.json").read_text())["owner"], expected_owner)
                self.assertEqual(copies.owned_remote_mirrors("alpha"), [original])
                use = mirror_arguments(replacement, "mirror-use")
                use.command = [sys.executable, "-c", """
from pathlib import Path
import json, sys
tree = Path(sys.argv[1])
assert (tree / 'source.txt').read_text() == 'complete replacement'
assert json.loads((tree / '.copy-record.json').read_text())['owner'] == 'beta'
""", str(tree)]
                copies.register_remote(replacement)
                self.assertEqual(copies.mirror_run(use), 0)
                diagnostic = self.remove_idle_mirrors("beta")
                self.assertFalse(tree.exists(), diagnostic)
                self.assertFalse(authority.exists(), diagnostic)

    def test_receive_keeps_complete_replacement_with_stale_removal_authority(self) -> None:
        for moment in ("payload", "record"):
            with self.subTest(moment=moment):
                original = self.mirror_record(path=self.mirror.parent / moment)
                authority = self.interrupt_mirror_removal(original, moment)
                replacement = replace(original, owner="beta", session="beta-session")
                tree = Path(original.path)
                _ = (tree / ".copy-record.json").write_text(json.dumps({
                    "kind": "remote-mirror", "owner": "beta", "repo": "repository", "session": "replacement-session",
                }))
                source = tree / "complete-source"
                _ = source.write_text("complete replacement")
                modified = source.stat().st_mtime_ns
                receive = mirror_arguments(replacement, "mirror-receive")
                receive.command = [sys.executable, "-c", """
from pathlib import Path
import sys
assert Path(sys.argv[1]).read_text() == 'complete replacement'
""", str(source)]
                self.assertEqual(copies.mirror_run(receive), 0)
                self.assertFalse(authority.exists())
                self.assertEqual(source.stat().st_mtime_ns, modified)
                self.assertEqual(json.loads((tree / ".copy-record.json").read_text())["owner"], "beta")
                use = mirror_arguments(replacement, "mirror-use")
                use.command = receive.command
                copies.register_remote(replacement)
                self.assertEqual(copies.mirror_run(use), 0)
                diagnostic = self.remove_idle_mirrors("beta")
                self.assertFalse(tree.exists(), diagnostic)

    def test_failed_admission_after_recovery_keeps_the_received_owner(self) -> None:
        for moment in ("payload", "record"):
            with self.subTest(moment=moment):
                original = self.mirror_record(path=self.mirror.parent / "slot-1")
                authority = self.interrupt_mirror_removal(original, moment)
                tree = Path(original.path)
                with self.admission() as (controller, config, request):
                    def receive(current: offload.ProcessController, settings: eligibility.OffloadConfig,
                                selected: offload.OffloadRequest,
                                repository: eligibility.KnownRepository) -> offload.TreeCopyFailed:
                        self.assertIs(current, controller)
                        self.assertEqual(settings.host, config.host)
                        mirror = offload.request_mirror(settings, selected, repository)
                        args = mirror_arguments(mirror, "mirror-receive")
                        args.command = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('fresh')",
                                        str(tree / "source.txt")]
                        self.assertEqual(copies.mirror_run(args), 0)
                        self.assertFalse(authority.exists())
                        return offload.TreeCopyFailed("The copy stopped after mirror receive")

                    with mock.patch.object(offload, "copy_tree_with_key", side_effect=receive) as copy:
                        result = offload.run_offload(controller, config, request, 0)
                    copy.assert_called_once()
                self.assertIsInstance(result, offload.DeclinedMacRun)
                expected_owner = "alpha"
                self.assertEqual(json.loads((tree / ".copy-record.json").read_text())["owner"], expected_owner)
                self.assertEqual(copies.owned_remote_mirrors("alpha"), [original])
                self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
                copies.register_remote(replace(original, owner=expected_owner))
                diagnostic = self.remove_idle_mirrors(expected_owner)
                self.assertFalse(tree.exists(), diagnostic)

    def interrupt_receive_recovery(self, original: remote_copy_records.RemoteMirror, moment: str, stage: str) -> None:
        tree = Path(original.path)
        key = (moment, stage)
        if key in self.interruption_seeds:
            _ = self.restore_interrupted_mirror(original, key)
            return
        authority = floor_claims.removal_authority_path(tree)
        receive = mirror_arguments(replace(original, owner="beta", session="beta-session"), "mirror-receive")
        parent_info = tree.parent.stat()
        mkdir = os.mkdir
        write_checked = build_folders.write_checked_removal_text
        unlink = build_folders.AuthorizedRemovalParent.unlink

        def make_empty_mirror(path: str | Path, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            mkdir(path, mode, dir_fd=dir_fd)
            if (stage == "clear" and path == tree.name and dir_fd is not None
                    and os.path.samestat(os.fstat(dir_fd), parent_info)):
                raise InterruptedError("receive stopped")

        def write_metadata(parent: build_folders.AuthorizedRemovalParent, name: str, content: str) -> None:
            write_checked(parent, name, content)
            if parent.path == tree and (stage, name) in (
                    ("record", floor_claims.MIRROR_RECORD), ("marker", floor_claims.MIRROR_MARK)):
                raise InterruptedError("receive stopped")

        def unlink_authority(parent: build_folders.AuthorizedRemovalParent, name: str) -> None:
            if stage == "authority" and parent.path == authority.parent and name == authority.name:
                raise InterruptedError("receive stopped")
            unlink(parent, name)

        with (mock.patch.object(os, "mkdir", side_effect=make_empty_mirror),
              mock.patch.object(build_folders, "write_checked_removal_text", side_effect=write_metadata),
              mock.patch.object(build_folders.AuthorizedRemovalParent, "unlink", new=unlink_authority),
              self.assertRaisesRegex(InterruptedError, "receive stopped")):
            _ = copies.mirror_run(receive)
        self.assertFalse((tree / "leftover").exists())
        self.assertEqual((tree / floor_claims.MIRROR_RECORD).exists(), stage != "clear")
        self.assertEqual((tree / floor_claims.MIRROR_MARK).exists(), stage in ("marker", "authority"))
        self.assertTrue(authority.is_file())
        self.save_interrupted_mirror(original, key)

    def test_registered_owner_removes_after_each_receive_recovery_interruption(self) -> None:
        for moment in ("payload", "record"):
            for stage in ("clear", "record", "marker", "authority"):
                with self.subTest(moment=moment, stage=stage):
                    original = self.mirror_record(path=self.mirror.parent / f"{moment}-{stage}")
                    authority = self.interrupt_mirror_removal(original, moment)
                    self.interrupt_receive_recovery(original, moment, stage)
                    self.remove_trees_through_cli("alpha")
                    self.assertFalse(Path(original.path).exists())
                    self.assertFalse(authority.exists())
                    self.assertEqual(copies.owned_remote_mirrors("alpha"), [])

    def test_repeated_receive_keeps_registered_owner_after_each_recovery_interruption(self) -> None:
        for moment in ("payload", "record"):
            for stage in ("clear", "record", "marker", "authority"):
                with self.subTest(moment=moment, stage=stage):
                    original = self.mirror_record(path=self.mirror.parent / f"{moment}-{stage}")
                    authority = self.interrupt_mirror_removal(original, moment)
                    self.interrupt_receive_recovery(original, moment, stage)
                    receive = mirror_arguments(replace(original, owner="beta"), "mirror-receive")
                    self.assertEqual(copies.mirror_run(receive), 0)
                    tree = Path(original.path)
                    record = cast(dict[str, object], json.loads((tree / ".copy-record.json").read_text()))
                    self.assertEqual(record["owner"], "alpha")
                    self.assertEqual(record["repo"], original.repository.name)
                    self.assertTrue((tree / ".mac-test-mirror").exists())
                    self.assertFalse(authority.exists())
                    self.remove_trees_through_cli("alpha")
                    self.assertFalse(tree.exists())

    def test_sweep_finds_mirror_after_each_receive_recovery_interruption(self) -> None:
        for moment in ("payload", "record"):
            for stage in ("clear", "record", "marker", "authority"):
                with self.subTest(moment=moment, stage=stage):
                    original = self.mirror_record(path=self.mirror.parent / f"{moment}-{stage}")
                    _ = self.interrupt_mirror_removal(original, moment)
                    self.interrupt_receive_recovery(original, moment, stage)
                    tree = Path(original.path)
                    with copies.local_mirror_lease(tree, "active-session", create=False):
                        with copies.mirror_sweep_leases(tree.parent) as protected:
                            self.assertIn(tree, protected.busy)

    def test_replacement_owner_removes_despite_another_owners_stale_authority(self) -> None:
        original = self.mirror_record()
        authority = self.interrupt_mirror_removal(original, "record")
        replacement = replace(original, owner="beta")
        record = self.mirror / ".copy-record.json"
        _ = record.write_text(json.dumps({"owner": "beta", "repo": replacement.repository.name}))
        with self.assertRaisesRegex(copies.CopyError, "another owner"):
            _ = copies.mirror_remove(mirror_arguments(original, "mirror-remove"))
        self.assertTrue(record.exists())
        self.assertTrue(authority.exists())
        self.assertEqual(copies.mirror_remove(mirror_arguments(replacement, "mirror-remove")), 0)
        self.assertFalse(self.mirror.exists())
        self.assertFalse(authority.exists())

    def test_registered_owner_removes_after_recovered_receive_and_failed_admission(self) -> None:
        for moment in ("payload", "record"):
            with self.subTest(moment=moment):
                original = self.mirror_record(path=self.mirror.parent / "slot-1")
                _ = self.interrupt_mirror_removal(original, moment)
                with self.admission() as (controller, config, request):
                    def receive(current: offload.ProcessController, settings: eligibility.OffloadConfig,
                                selected: offload.OffloadRequest,
                                repository: eligibility.KnownRepository) -> offload.TreeCopyFailed:
                        self.assertIs(current, controller)
                        mirror = offload.request_mirror(settings, selected, repository)
                        args = mirror_arguments(mirror, "mirror-receive")
                        self.assertEqual(copies.mirror_run(args), 0)
                        return offload.TreeCopyFailed("The copy stopped after mirror receive")

                    with mock.patch.object(offload, "copy_tree_with_key", side_effect=receive) as copy:
                        result = offload.run_offload(controller, config, request, 0)
                    copy.assert_called_once()
                self.assertIsInstance(result, offload.DeclinedMacRun)
                self.assertEqual(copies.owned_remote_mirrors("alpha"), [original])
                self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
                self.remove_trees_through_cli("alpha")
                self.assertFalse(Path(original.path).exists())
                self.assertEqual(copies.owned_remote_mirrors("alpha"), [])

    def reported_pid(self, output: TextIO, label: str) -> int:
        for line in output:
            if line.startswith(label + " "):
                pid = int(line.split()[1])
                self.assertGreater(pid, 0)
                return pid
        self.fail(f"The fixture did not report {label}")

    def test_slot_shell_child_keeps_the_lease_after_both_parents_end(self) -> None:
        self.mirror = self.root / ".local/state/build-target/mirror/repository"
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        tool_home = self.root / "slot-tools"
        lint = tool_home / ".claude/scripts/lint/lint"
        lint.parent.mkdir(parents=True)
        _ = lint.write_text("#!/bin/bash\n(cd /; exec sleep 600) &\nprintf 'SHELL %s\\n' \"$$\"\nprintf 'CHILD %s\\n' \"$!\"\nwait\n")
        lint.chmod(0o755)
        program = '''
import os
import subprocess
import sys
from scripts.mac_test import linux_runner
print('RUNNER', os.getpid(), flush=True)
subprocess.run(['bash', sys.argv[1]], check=True, pass_fds=linux_runner.execution_descriptors())
'''
        command = [sys.executable, str(Path(copies.__file__)), "mirror-use", "--path", mirror.path,
                   "--owner", mirror.owner, "--repository", mirror.repository.name,
                   "--session", mirror.session, "--", sys.executable, "-c", program, str(lint)]
        owner = self.enterContext(launch_process(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        with ExitStack() as descriptors:
            try:
                if owner.stdout is None:
                    self.fail("The owner has no output stream")
                output = cast(TextIO, owner.stdout)
                runner = self.reported_pid(output, "RUNNER")
                shell = self.reported_pid(output, "SHELL")
                child = self.reported_pid(output, "CHILD")
                self.assertGreater(runner, 0)
                self.assertGreater(child, 0)
                runner_end = open_descendant_pidfd(runner)
                _ = descriptors.callback(os.close, runner_end)
                shell_end = open_descendant_pidfd(shell)
                _ = descriptors.callback(os.close, shell_end)
                child_end = open_descendant_pidfd(child)
                _ = descriptors.callback(os.close, child_end)
                try:
                    owner.terminate()
                    try:
                        _ = owner.wait(timeout=TEST_HANG_GUARD_SECS)
                    except subprocess.TimeoutExpired:
                        self.fail(f"owner {owner.pid} did not exit after SIGTERM")
                    for pid, descriptor in ((runner, runner_end), (shell, shell_end)):
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                        self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0],
                                        f"process {pid} did not exit after SIGKILL")
                    with self.assertRaisesRegex(copies.CopyError, "holder-session"):
                        _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
                    self.assertTrue((self.mirror / ".copy-record.json").exists())
                finally:
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(child_end, signal.SIGKILL)
            finally:
                if owner.poll() is None:
                    owner.send_group_signal(signal.SIGKILL)
                try:
                    _ = owner.communicate(timeout=TEST_HANG_GUARD_SECS)
                except subprocess.TimeoutExpired:
                    self.fail(f"owner {owner.pid} did not close its output and exit after cleanup")

    def test_workspace_repairs_a_stale_lock_and_a_damaged_index(self) -> None:
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                with registered_workspace("alpha", self.source, "HEAD", name="repaired", branch="worker") as tree:
                    cache = (tree / "target").resolve()
                    _ = (tree / ".git/index.lock").write_text("stopped writer")
                    if damaged:
                        _ = (tree / ".git/index").write_bytes(b"broken")
                    copies.initialize_git(tree, self.source)
                    self.assertFalse((tree / ".git/index.lock").exists())
                    _ = copies.git(tree, "read-tree", "HEAD")
                    self.assertEqual((tree / "source.txt").read_text(), "content\n")
                self.assertTrue(tree.exists())
                with registered_workspace("alpha", self.source, "HEAD", name="repaired", branch="worker") as reused:
                    self.assertEqual(reused, tree)
                    self.assertEqual((reused / "target").resolve(), cache)
                    self.assertEqual((reused / "source.txt").read_text(), "content\n")
                    self.assertFalse((reused / ".git/index.lock").exists())

    @contextmanager
    def admission(self, *, free_gib: float = 200) -> Generator[tuple[offload.ProcessController,
            eligibility.OffloadConfig, offload.OffloadRequest]]:
        settings = self.root / "target.conf"
        _ = write_config_fixture(settings, "", template="mac_test")
        target = target_config.SshTarget("mac", "macos", settings)
        config = eligibility.OffloadConfig(True, eligibility.SshConnectionSettings("host", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS),
                                      1, 1, 1, "1", {"mirror_busy_backoff_s": "120"})
        request = offload.OffloadRequest(self.source, "package", "call", offload.NO_RESULT_FILE, (),
                                        target="mac", owner="new-owner", holder_session="new-session")
        controller = offload.ProcessController()
        mirror = claim_state.mac_repository_identity(str(self.source))
        assert isinstance(mirror, claim_state.ResolvedMacMirror), mirror

        def claim(arguments: Sequence[str], attempt: offload.LocalClaimAttempt) -> None:
            args = mac_test.parser().parse_args(list(arguments[2:]), namespace=mac_test.CliArguments())
            output = io.StringIO()
            with redirect_stdout(output):
                status = mac_test.command_claim(args, mac_test.state_paths(args.target))
            reply = offload.CommandOutput(status, output.getvalue(), "")
            attempt.answer = offload.read_claim_answer(reply)
            _ = controller.accept_claim_reply(reply)

        def release(current: offload.ProcessController, name: str, *, deadline: object = None
                    ) -> offload.ClaimReleaseConfirmed:
            _ = deadline
            self.assertIs(current, controller)
            identity = current.claim_identity
            if isinstance(identity, claim_state.NoClaimIdentity):
                return offload.ClaimReleaseConfirmed()
            args = mac_test.CliArguments()
            args.pid = os.getpid()
            args.target = name
            args.claim_id, args.episode, args.attempt = identity.claim_id, identity.episode, identity.attempt
            _ = mac_test.command_release(args, mac_test.state_paths(name))
            current.claim_identity = claim_state.NO_CLAIM_IDENTITY
            return offload.ClaimReleaseConfirmed()

        checkout = self.root / "build/repository/mac"

        @contextmanager
        def hold(current: offload.ProcessController, _settings: eligibility.OffloadConfig,
                 selected: offload.OffloadRequest, repository: eligibility.KnownRepository
                 ) -> Generator[remote_copy_records.RemoteFixedFolder]:
            self.assertIs(current, controller)
            self.assertIsInstance(current.claim_identity, claim_state.ClaimIdentity)
            folder = remote_copy_records.RemoteFixedFolder(selected.owner, copies.SelectedRepository(repository.name),
                                             config.host, str(checkout), selected.holder_session)
            with copies.remote_lease(folder):
                copies.record_remote_holder(folder)
                token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(checkout))
                try:
                    yield folder
                finally:
                    offload.offload_fixed_folder.reset(token)
                    copies.unregister_remote(folder.host, folder.path)
                    self.assertEqual(current.fixed_clearance, offload.FixedOffloadClearance.PERMITTED)
                    current.fixed_clearance = offload.FixedOffloadClearance.CONFIRMED

        def stream(arguments: Sequence[str]) -> offload.ReportedMacStatus:
            self.assertIn("mirror-use", arguments[-1])
            self.assertEqual([record.path for record in remote_copy_records.remote_registrations()
                              if isinstance(record, remote_copy_records.RemoteFixedFolder) and record.owner == "new-owner"],
                             [str(checkout)])
            return offload.ReportedMacStatus(0, offload.CleanupKept())

        def claim_lease(_config: eligibility.OffloadConfig, selected: offload.OffloadRequest,
                        repository: eligibility.KnownRepository) -> remote_copy_records.RemoteMirror:
            self.assertEqual(repository.name, "repository")
            self.assertEqual(selected.target, "mac")
            return replace(self.mirror_record(selected.owner, self.mirror.parent / f"slot-{selected.slot}"),
                           session=selected.holder_session)

        with (
            mock.patch.object(eligibility, "mac_step_eligibility", return_value=eligibility.KnownRepository("repository")),
            mock.patch.object(claim_state, "mac_repository_identity", return_value=replace(mirror, mirror_name="repository")),
            mock.patch.object(target_config, "configured_ssh_target", return_value=target),
            mock.patch.object(offload, "request_mirror", side_effect=claim_lease),
            mock.patch.object(offload, "remote_fixed_folder", side_effect=hold),
            mock.patch.object(mac_test, "start_claim_watcher"),
            mock.patch.object(controller, "complete_claim", side_effect=claim),
            mock.patch.object(offload, "copy_tracked_scripts", return_value=True),
            mock.patch.object(offload, "copy_tree_with_key", return_value=offload.CopiedTree(offload.KnownTreeKey("tree"))),
            mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(free_gib, "host")),
            mock.patch.object(offload, "check_current_leftovers", return_value=offload_folder_record.LeftoversEnded()),
            mock.patch.object(offload, "remote_test_command", return_value="true"),
            mock.patch.object(offload, "release_claim", side_effect=release),
            mock.patch.object(controller, "stream_mac_run", side_effect=stream),
            mock.patch("scripts.buildlog.sync.sync_target", return_value=0),
        ):
            yield controller, config, request

    def test_new_admission_refuses_a_busy_first_mirror_and_keeps_both_owners(self) -> None:
        first = self.mirror_record("first-owner", self.mirror.parent / "slot-1")
        second = self.mirror_record("second-owner", self.mirror.parent / "slot-2")
        self.assertEqual(publish_mirror(first), 0)
        self.assertEqual(publish_mirror(second), 0)
        with (self.admission() as (controller, config, request), copies.remote_lease(first),
              mock.patch.object(offload, "write_mirror_busy") as record_busy):
            result = offload.run_offload(controller, config, request, 0)
            record_busy.assert_called_once_with(config, "repository", "mac")
        self.assertIsInstance(result, offload.BusyMacDecline)
        self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
        for mirror in (first, second):
            self.assertEqual(copies.owned_remote_mirrors(mirror.owner), [mirror])
            self.assertEqual(json.loads((Path(mirror.path) / ".copy-record.json").read_text())["owner"], mirror.owner)

    def test_busy_refusal_names_the_session_from_the_unit_owner_chain(self) -> None:
        run = self.root / "unit-run"
        owner = fixture_member("showrunner", name="director-session")
        _ = staff.set_run(owner.id, staff.OpenRun(run))
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"UNIT_RUN_DIR", "UNIT_SESSION_DIR", "PLAN_DELEGATE_BOARD_DIR",
                                      "PLAN_DELEGATE_SESSION_DIR",
                                      "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"}}
        environment.update(UNIT_RUN_DIR=str(run),
                           CLAUDE_CODE_SESSION_ID="worker-shell-session")
        with mock.patch.dict(os.environ, environment, clear=True):
            args = offload.parser().parse_args([
                "run", "--repo-root", str(self.source), "--package", "repository", "--call-id", "owner-chain",
            ], namespace=offload.CliArguments())
            request = offload.request_from_arguments(args)
            config = eligibility.read_config()
            mirror = offload.request_mirror(config, request, eligibility.KnownRepository("repository"))
            with copies.remote_lease(mirror):
                copies.register_remote(mirror)
                with self.assertRaisesRegex(copies.CopyError, f"busy; held by session {owner.current_session}"):
                    copies.remove_trees(mirror.owner)

    def test_failed_admission_keeps_both_local_and_remote_owners(self) -> None:
        first = self.mirror_record("first-owner", self.mirror.parent / "slot-1")
        second = self.mirror_record("second-owner", self.mirror.parent / "slot-2")
        self.assertEqual(publish_mirror(first), 0)
        self.assertEqual(publish_mirror(second), 0)
        with self.admission(free_gib=0) as (controller, config, request):
            result = offload.run_offload(controller, config, request, 0)
        self.assertIsInstance(result, offload.DeclinedMacRun)
        self.assertEqual(copies.owned_remote_mirrors("first-owner"), [first])
        self.assertEqual(copies.owned_remote_mirrors("second-owner"), [second])
        self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
        for mirror in (first, second):
            self.assertEqual(json.loads((Path(mirror.path) / ".copy-record.json").read_text())["owner"], mirror.owner)

    def test_fixed_admission_keeps_both_old_mirror_owners(self) -> None:
        first = self.mirror_record("first-owner", self.mirror.parent / "slot-1")
        second = self.mirror_record("second-owner", self.mirror.parent / "slot-2")
        self.assertEqual(publish_mirror(first), 0)
        self.assertEqual(publish_mirror(second), 0)
        with self.admission() as (controller, config, request):
            result = offload.run_offload(controller, config, request, 0)
        self.assertIsInstance(result, offload.PassedOnMac)
        self.assertEqual(copies.owned_remote_mirrors("second-owner"), [second])
        self.assertEqual(copies.owned_remote_mirrors("first-owner"), [first])
        self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
        self.assertEqual(json.loads((Path(second.path) / ".copy-record.json").read_text())["owner"], "second-owner")

    def test_mac_adopts_a_wait_claim_after_leasing_its_mirror(self) -> None:
        selected = self.mirror_record("selected-owner", self.mirror.parent / "slot-1")
        unused = self.mirror_record("unused-owner", self.mirror.parent / "slot-2")
        self.assertEqual(publish_mirror(selected), 0)
        self.assertEqual(publish_mirror(unused), 0)
        with self.admission() as (controller, config, request), copies.remote_lease(unused):
            paths = mac_test.state_paths("mac")
            session = NoOwningSession()
            args = mac_test.CliArguments()
            args.pid, args.target = os.getpid(), "mac"
            args.repo_root, args.package = str(request.repo_root), request.package
            args.settings = str(self.root / "target.conf")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(mac_test.command_claim_wait(args, paths, session=session), 0)
            reserved, = claim_state.read_claims(paths)
            identity = claim_state.claim_identity(reserved.record)
            request = replace(request, admission=offload.MacClaimFromWait(args.pid, identity, session))
            complete = controller.complete_claim

            def adopt(arguments: Sequence[str], attempt: offload.LocalClaimAttempt) -> None:
                self.assertEqual(arguments[arguments.index("--from-pid") + 1], str(args.pid))
                with self.assertRaises(copies.BusyRemoteMirror), copies.remote_lease(selected):
                    self.fail("Claim adoption must hold the selected mirror lease.")
                complete(arguments, attempt)

            with mock.patch.object(controller, "complete_claim", side_effect=adopt) as adoption:
                result = offload.run_offload(controller, config, request, 0)
            adoption.assert_called_once()
            self.assertEqual(claim_state.read_claims(paths), ())
        self.assertIsInstance(result, offload.PassedOnMac)
        self.assertEqual(controller.attempt_evidence.slot, 1)
        self.assertEqual(copies.owned_remote_mirrors("unused-owner"), [unused])
        self.assertEqual(copies.owned_remote_mirrors("new-owner"), [])
        self.assertEqual(json.loads((Path(unused.path) / ".copy-record.json").read_text())["owner"], unused.owner)
        self.assertEqual(json.loads((Path(selected.path) / ".copy-record.json").read_text())["owner"], selected.owner)

    def test_refresh_keeps_the_owner_until_the_selected_run_starts(self) -> None:
        mirror = self.mirror_record()
        self.assertEqual(publish_mirror(mirror), 0)
        args = mirror_arguments(replace(mirror, owner="next-owner"), "mirror-receive")
        self.assertEqual(copies.mirror_run(args), 0)
        self.assertEqual(json.loads((self.mirror / ".copy-record.json").read_text())["owner"], "alpha")
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [mirror])

    def test_cancelled_sweep_releases_real_locks_for_admission_and_owner_removal(self) -> None:
        from scripts.mac_test.mirror_root import MacMirrorRoot
        self.assertEqual(target_config.ssh_target_state_directory("linux"), self.root / "build-targets/linux")
        mirror = self.mirror_record(path=MacMirrorRoot.read(conf.read("mac_test")).local_path() / "repository")
        self.assertEqual(publish_mirror(mirror), 0)
        entered, cancel = Event(), Event()

        def hold(*arguments: object, **keywords: object) -> int:
            self.assertTrue(arguments)
            self.assertIn("policy", keywords)
            # The sweep holds a mirror only while it removes one group from it.
            with build_folders.mac_mirror_hold(Path(mirror.path), build_folders.MacMirrorHold.EXCLUSIVE):
                entered.set()
                self.assertTrue(cancel.wait(TEST_HANG_GUARD_SECS), "the sweep did not receive cancellation")
                raise InterruptedError("cancelled sweep")

        with (mock.patch.object(floor_claims, "subprocess", subprocess),
              mock.patch.object(sweep, "hold_floor", side_effect=hold),
              ThreadPoolExecutor(max_workers=2) as executor):
            pending = executor.submit(sweep.main, ["--floor-only", "--host", "mac"])
            try:
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS), "the sweep did not enter the floor check")
                with self.assertRaisesRegex(copies.CopyError, "busy"):
                    copies.remove_trees("alpha")
                with self.admission() as (controller, config, request):
                    attempted = Event()
                    complete = controller.complete_claim

                    def claim(arguments: Sequence[str], attempt: offload.LocalClaimAttempt) -> None:
                        attempted.set()
                        complete(arguments, attempt)

                    with mock.patch.object(controller, "complete_claim", side_effect=claim):
                        admission = executor.submit(offload.run_offload, controller, config, request, 0)
                        self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS),
                                        "admission did not reach the claim attempt")
                        self.assertFalse(admission.done())
                        cancel.set()
                        try:
                            result = admission.result(timeout=TEST_HANG_GUARD_SECS)
                        except TimeoutError:
                            self.fail("admission did not finish after the sweep was cancelled")
                self.assertIsInstance(result, offload.PassedOnMac)
                self.assertTrue(Path(mirror.path).exists())
            finally:
                cancel.set()
            with self.assertRaisesRegex(InterruptedError, "cancelled sweep"):
                try:
                    _ = pending.result(timeout=TEST_HANG_GUARD_SECS)
                except TimeoutError:
                    self.fail("the sweep did not exit after cancellation")
        remove = copies.remove_remote_mirror
        attempts: list[str] = []

        def observe(selected: remote_copy_records.RemoteMirror) -> None:
            started = time.monotonic()
            try:
                remove(selected)
            except copies.RemoteHostUnreachable as error:
                attempts.append(f"{time.monotonic() - started:.3f}s; receiver result unavailable; " +
                                f"timeout source: caller SSH; {error}")
                raise
            except copies.CopyError as error:
                attempts.append(f"{time.monotonic() - started:.3f}s; receiver result: {error}; " +
                                "timeout source: receiver diagnostic")
                raise
            attempts.append(f"{time.monotonic() - started:.3f}s; receiver result: rc=0; timeout source: none")

        with mock.patch.object(copies, "remove_remote_mirror", side_effect=observe):
            try:
                copies.remove_trees("alpha")
            except copies.CopyError as error:
                self.fail("\n".join((str(error), *attempts)))
        self.assertFalse(Path(mirror.path).exists(), "\n".join(attempts))

    def test_remote_removal_bounds_claim_readers_and_receipt_checks(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        config = conf.path("copies")
        # Keep the 6 s reserve for the sender. A loaded gate can delay the fixture ssh and receiver starts.
        reply_reserve = 6.0
        _ = write_config_fixture(config, "git_timeout_seconds=12\n")
        _ = self.enterContext(mock.patch.object(copies, "MIRROR_REMOVAL_REPLY_RESERVE_SECONDS", reply_reserve))
        allowance = remote_copy_records.load_config().git_timeout_seconds
        with self.subTest(wait="mixed receiver versions"):
            mirror = self.mirror_record(path=self.root / "wire-test")
            words: list[str] = []

            def receive(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                self.assertEqual(options["timeout"], allowance)
                words.extend(shlex.split(command[-1].partition("; copies_status=")[0]))
                return subprocess.CompletedProcess(command, 0, "rc=0\n", "")

            with (mock.patch.object(subprocess, "run", side_effect=receive),
                  mock.patch.object(copies, "unregister_remote")):
                copies.remove_remote_mirror(mirror)
            self.assertNotIn("--deadline-seconds", words)
            self.assertEqual(words[0], "COPIES_REMOVAL_DEADLINE_SECONDS=6.0")
            with (mock.patch.dict(os.environ),
                  mock.patch.object(time, "monotonic", return_value=100.0),
                  mock.patch.object(copies, "remove_leased_mirror", return_value=0),
                  mock.patch.object(worker_lifecycle, "operation_deadline",
                                    wraps=worker_lifecycle.operation_deadline) as deadline):
                _ = os.environ.pop("COPIES_REMOVAL_DEADLINE_SECONDS", None)
                self.assertEqual(copies.main(words[3:]), 0)
            deadline.assert_called_once_with(deadline=100.0 + allowance)

        launcher = self.root / ".claude/scripts/lib/py"
        original = launcher.with_name("py-original")
        _ = launcher.rename(original)
        _ = launcher.write_text(f"#!{sys.executable} -S\n" + f"RECEIVER_CLOCK = {RECEIVER_CLOCK!r}\n" + """import os
from pathlib import Path
import sys
import time

arguments = sys.argv[1:]
program = Path(arguments[0]).name
case = Path(os.environ["REMOVAL_CASE"])

def record(name):
    (case / name).write_text(str(os.getpid()))

def hold():
    time.sleep(24 if case.name == "receipt" else 12)
    raise SystemExit(1)

if program == "copies.py" and arguments[1:] and arguments[1] == "mirror-remove":
    record("receiver.pid")
    os.environ["REMOVAL_RECEIVER"] = "1"
    del os.environ["STAFF_FILE"]
    os.chdir(Path(__file__).resolve().parents[2])
    command = RECEIVER_CLOCK + 'sys.argv = sys.argv[1:]\\nrunpy.run_path(sys.argv[0], run_name="__main__")'
    os.execv(sys.executable, [sys.executable, "-S", "-c", command, *arguments])
if os.environ.get("REMOVAL_RECEIVER"):
    if program == "floor_claims.py" or (program == "-c" and "def read_claims(" in arguments[1]):
        reader = "local" if program == "floor_claims.py" else "remote"
        record(reader + ".pid")
        if case.name == "combined" and reader == "remote":
            time.sleep(9)
        elif case.name == "partial" and reader == "local":
            os.write(1, b'{"repositories":')
            hold()
        elif case.name == "exit" and reader == "local":
            os.write(1, b'{"repositories": [], "mirrors": []}\\n')
            hold()
        elif case.name == "fits":
            time.sleep(0.15)
    elif program == "staff.py":
        record("receipt.pid")
        if case.name == "receipt":
            hold()
        os.environ["STAFF_FILE"] = os.environ["REMOVAL_STAFF_FILE"]
original = str(Path(__file__).with_name("py-original"))
os.execv(original, [original, *arguments])
""")
        launcher.chmod(0o755)
        owner = staff.native_id("11111111-1111-4111-8111-111111111111")
        parent = staff.native_id("22222222-2222-4222-8222-222222222222")
        receipt = staff.RetiredUnitCopyCleanup("a" * 32, "natedev", (owner,), (owner,), parent)
        request = staff.RetiredCopyCleanupRequest(owner, receipt.token, receipt.machine)
        staff_file = Path(os.environ["STAFF_FILE"])
        # The combined case charges six seconds to the local read and nine to the remote read.
        # Each read fits alone. Together they exceed the shared 14 s deadline.
        for name, receiver_seconds, advance, started, refusal in (
            ("combined", 14, 6, "remote", "claim evidence unavailable"),
            ("partial", 6, 4, "local", "claim evidence unavailable"),
            ("exit", 6, 4, "local", "claim evidence unavailable"),
            ("record", 11, 7, "remote", "timed out acquiring lock"),
            ("receipt", 17, 12, "receipt", "staff remote deadline expired"),
            ("fits", 15, 0, "receipt", ""),
        ):
            if name == "partial":
                # The combined case starts a new interpreter through the real fixture SSH.
                self.enterContext(fork_removal_receivers(launcher))
            with self.subTest(wait=name):
                _ = write_config_fixture(config, f"git_timeout_seconds={receiver_seconds + reply_reserve:g}\n")
                allowance = remote_copy_records.load_config().git_timeout_seconds
                case = self.root / name
                case.mkdir()
                tree = self.mirror.with_name(name)
                mirror = self.mirror_record(owner, tree)
                write_text_atomic(staff_file, staff.StaffSnapshot(()).encode())
                _ = fixture_member("showrunner", name="removal", runtime_id=parent)
                member = fixture_member("unit", name=name, parent=parent, runtime_id=owner)
                self.assertEqual(member.id, owner)
                self.assertEqual(publish_mirror(mirror), 0)
                write_text_atomic(staff_file, staff.StaffSnapshot(
                    (), retirement_cleanup={owner: receipt}).encode())
                lock_path = floor_claims.record_lock_path(tree)
                hold = file_lock.exclusive(lock_path) if name == "record" else nullcontext()
                with (mock.patch.dict(os.environ, {"REMOVAL_CASE": str(case),
                                                  "REMOVAL_ADVANCE_SECONDS": str(advance),
                                                  "REMOVAL_STAFF_FILE": str(staff_file)}), hold):
                    before = time.monotonic()
                    error = None
                    try:
                        with copies.remote_lease(mirror):
                            copies.remove_remote_mirror(mirror, retirement=request)
                    except copies.CopyError as caught:
                        error = caught
                    elapsed = time.monotonic() - before + advance
                children = ", ".join(sorted(path.stem for path in case.glob("*.pid")))
                diagnostic = f"{elapsed:.3f}s of {allowance}s; receiver result: {error}; children: {children}"
                self.assertLess(elapsed, allowance, diagnostic)
                self.assertTrue((case / (started + ".pid")).exists(), diagnostic)
                if refusal:
                    self.assertIsInstance(error, copies.CopyError, diagnostic)
                    self.assertNotIsInstance(error, copies.RemoteHostUnreachable, diagnostic)
                    self.assertIn(refusal, str(error), diagnostic)
                else:
                    self.assertIsNone(error, diagnostic)
                self.assertEqual(tree.exists(), bool(refusal), diagnostic)
                self.assertEqual(remote_copy_records.remote_record_path(mirror).exists(), bool(refusal), diagnostic)
                self.assertEqual(staff.snapshot().retirement_cleanup[owner], receipt)
                for path in case.glob("*.pid"):
                    pid = int(path.read_text())
                    self.assertIsInstance(process_identity.proc_table_start(pid, Path("/proc")),
                                          process_identity.Gone, f"{path.name}: {diagnostic}")
                with (copies.remote_lease(mirror),
                      build_folders.mac_mirror_hold(tree, build_folders.MacMirrorHold.EXCLUSIVE)):
                    for path in (lock_path, floor_claims.mirror_lock_path(tree),
                                 floor_claims.mirror_parent_lock_path(tree)):
                        with file_lock.exclusive(path, wait=False) as status:
                            self.assertIs(status, file_lock.LockResult.ACQUIRED, diagnostic)

    def test_doc_checkout_uses_only_the_copy_owner_reply(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "direct/verify.sh").read_text()
        checkout = source[source.index("doc_checkout() {"):source.index("doc_record() {")]
        self.assertNotIn('[[ -d "$DOC_CHECKOUT/.git" ]]', checkout)


if __name__ == "__main__":
    _ = unittest.main()
