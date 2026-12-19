"""Use temporary Git repositories to verify backup and restore."""

from __future__ import annotations

from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
import shlex
import shutil
import signal
import socket
from dataclasses import replace
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import NoReturn
import subprocess

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from tempfile import TemporaryDirectory
import tarfile
import time
import unittest
import uuid
from unittest.mock import patch

from scripts.agents import remote
from scripts.copies import copies
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import conf
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.socket_test_support import short_socket_directory
from scripts.message import send
from scripts.message.session_records import process_start
from scripts.production import log_backup, record_store, session_staff, staff, tidy_wrapped, unit_lookup
from scripts.production.production_doc import Production, production_backup_checkout, production_backup_root, read_production
from scripts.production.production_names import BACKUP_DOCUMENT_DIRECTORY, LEGACY_COPIES
from scripts.production.staff_test_support import duty_holder_fixture, fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.production.update_registration import QuestionStaff


class LogBackupTests(unittest.TestCase):
    def test_production_check_keeps_backups_until_hourly_migration(self) -> None:
        with (TemporaryDirectory() as folder,
              patch.dict(os.environ, fixture_git_environment(Path(folder)), clear=True)):
            root = Path(folder)
            _ = log_backup.git(root, "init", "-q", "--initial-branch=integration")
            document = root / "production.md"
            check = Path(__file__).with_name("production_check.sh")
            state = root / "state"
            log = root / "LOG.md"
            with (isolated_staff_file(root / "staff.json", {}),
                  patch.dict(os.environ, {"HOME": str(root), "SHOWRUNNER_STATE_DIR": str(state)})):
                owner = fixture_member("showrunner", name="backup-owner",
                                       doc=staff.LiveDoc(remote.local_machine(), document),
                                       showrunner_log=staff.ShowrunnerLog(log.relative_to(document.parent)))
                legacy = state / owner.id / LEGACY_COPIES
                backup_root = production_backup_root()
                migrated = backup_root / owner.id / LEGACY_COPIES

                def no_history(identities: object) -> NoReturn:
                    raise AssertionError(f"{identities}: no Git history to publish")

                no_mirror = log_backup.MacPeer(no_history, no_history, no_history)

                cases = (("before migration", "running", 0, 1),
                         ("migration conflict", "running", 0, 2),
                         ("after migration", "running", 0, 2),
                         ("after wrap", "wrapped", 2, 2),
                         ("while paused", "paused", 1, 2))
                with self.subTest(stage="wrap while the first copy holds the lock"):
                    _ = document.write_text("- **Merge branch:** `integration`\n")
                    _ = log.write_bytes(b"LOG during wrap\n")
                    state_file = state / owner.id / "state.json"
                    state_file.parent.mkdir(parents=True)
                    _ = state_file.write_text("{}")

                    def wrap_during_check(member: staff.StaffRow) -> Production:
                        production = read_production(member)
                        self.assertFalse(legacy.exists())
                        _ = staff.set_doc(owner.id, staff.WrappedDoc(remote.local_machine(), document))
                        with self.assertRaises(tidy_wrapped.TidyRefused):
                            _ = tidy_wrapped.tidy(owner.name)
                        self.assertTrue(state_file.exists())
                        return production

                    with (patch.object(tidy_wrapped, "STATE_DIR", state),
                          patch.object(copies, "remove_trees"),
                          patch.object(record_store, "staff_store_folders", return_value=())):
                        with patch.object(log_backup, "read_production", side_effect=wrap_during_check):
                            log_backup.backup_during_check(backup_root, state, owner.id)
                        (copied,) = legacy.iterdir()
                        _ = tidy_wrapped.tidy(owner.name)
                        self.assertEqual((migrated / copied.name).read_bytes(), b"LOG during wrap\n")
                        log_backup.backup_during_check(backup_root, state, owner.id)
                        self.assertFalse(state_file.parent.exists())
                    _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), document))
                    (migrated / copied.name).unlink()

                for stage, status, code, count in cases:
                    with self.subTest(stage=stage):
                        if stage == "migration conflict":
                            migrated.mkdir(parents=True, exist_ok=True)
                            (copied,) = legacy.iterdir()
                            conflict = migrated / copied.name
                            _ = conflict.write_bytes(b"Different content")
                            self.assertEqual(log_backup.backup_all(backup_root, state, staff.StaffSnapshot(()),
                                                                  no_mirror, 1, hourly=True), 1)
                            conflict.unlink()
                        elif stage == "after migration":
                            self.assertEqual(log_backup.backup_all(backup_root, state, staff.StaffSnapshot(()),
                                                                  no_mirror, 1, hourly=True), 0)
                            expected = {path.name: path.read_bytes() for path in legacy.iterdir()}
                            self.assertEqual({path.name: path.read_bytes() for path in migrated.iterdir()}, expected)
                        _ = document.write_text(f"> **Status: PRODUCTION — {status}.**\n"
                                                + "- **Merge branch:** `integration`\n")
                        _ = log.write_text(stage)
                        result = subprocess.run(["zsh", str(check), owner.id], capture_output=True, text=True,
                                                env={**os.environ, "XDG_STATE_HOME": str(root)},
                                                check=False, timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", ""))
                        self.assertEqual(len(list(legacy.glob("log-*.md"))), count)

    def test_backup_restores_both_repositories_and_retries_after_wrap(self) -> None:
        with (TemporaryDirectory() as folder,
              patch.dict(os.environ, {**fixture_git_environment(Path(folder)),
                         "GIT_CONFIG_SYSTEM": os.devnull}, clear=True)):
            root = Path(folder)
            state = root / "staff-state"
            checkout = root / "worktree"
            checkout.mkdir()
            _ = log_backup.git(checkout, "init", "-q", "--initial-branch=integration")
            document = checkout / "demo-production.md"
            log = checkout / "LOG.md"
            notes = root / "staged-notes"
            notes.mkdir()
            document_bytes = b"- **Merge branch:** `integration`\r\n"
            _ = document.write_bytes(document_bytes)
            _ = log.write_bytes(b"First entry\r\n")
            note = notes / "review.txt"
            _ = note.write_bytes(b"\x00\xff\r\n")
            _ = (notes / ".gitattributes").write_text("* text eol=lf\n")
            mirror = root / "mac.git"
            mirror.mkdir()
            _ = log_backup.git(mirror, "init", "--bare", "--initial-branch=main")

            def collect() -> None:
                _ = log_backup.git(mirror, "gc", "--no-prune")

            def measure(identities: Sequence[staff.StaffId]) -> str:
                self.assertEqual(identities, [owner.id])
                return log_backup.command("du", "-sk", str(mirror))

            def all_ready(identities: Sequence[staff.StaffId]) -> log_backup.MirrorSetup:
                return log_backup.MirrorSetup(frozenset(identities), {})

            def bare_mirror(identity: staff.StaffId) -> log_backup.BackupMirror:
                self.assertEqual(identity, owner.id)
                return log_backup.BackupMirror(str(mirror), collect)

            destination = log_backup.MacPeer(bare_mirror, all_ready, measure)

            with isolated_staff_file(root / "staff.json", {}), patch.dict(os.environ, {"HOME": str(root)}):
                owner = fixture_member("showrunner", name="backup-owner",
                                       doc=staff.LiveDoc(remote.local_machine(), document),
                                       showrunner_log=staff.ShowrunnerLog(log.relative_to(document.parent)))
                live = staff.local_snapshot()
                legacy = state / owner.id / LEGACY_COPIES
                legacy.mkdir(parents=True)
                _ = (legacy / "log-old.md").write_bytes(b"Original copy\r\n")
                backup_root = production_backup_root()
                repository = production_backup_checkout(owner.id)
                with patch.object(log_backup, "staged_notes_directory", return_value=notes):
                    protected = checkout / "document" / "live.md"
                    protected.parent.mkdir()
                    _ = protected.write_bytes(b"Live document\n")
                    _ = log_backup.git(checkout, "init", "--initial-branch=main")
                    repository.parent.mkdir(parents=True)
                    with self.subTest(destination="link to production checkout"):
                        repository.symlink_to(checkout, target_is_directory=True)
                        self.assertEqual(log_backup.backup_all(backup_root, state, live, destination, 1), 1)
                        self.assertEqual(protected.read_bytes(), b"Live document\n")
                        repository.unlink()
                    displaced = mirror.with_name("unavailable.git")
                    _ = mirror.rename(displaced)
                    # A Mac mirror failure alone keeps the local backup and sends no alert.
                    self.assertEqual(log_backup.backup_all(backup_root, state, live, destination, 1), 0)
                    first = log_backup.git(repository, "rev-parse", "HEAD")
                    mirror = displaced.rename(mirror)
                    for item in (document, log):
                        item.unlink()
                    with self.subTest(wrap="new legacy copy before the next backup"):
                        late = legacy / "log-before-wrap.md"
                        _ = late.write_bytes(b"Late LOG copy\r\n")
                        wrapped_owner = replace(owner, doc=staff.WrappedDoc(remote.local_machine(), document))
                        identities = QuestionStaff.for_record(staff.StaffSnapshot((wrapped_owner,)))
                        with (patch.object(tidy_wrapped, "STATE_DIR", state),
                              patch.object(copies, "remove_trees"),
                              patch.object(record_store, "staff_store_folders", return_value=())):
                            _ = tidy_wrapped.tidy(owner.name, identities=identities)
                        self.assertFalse(legacy.exists())
                        self.assertEqual((backup_root / owner.id / LEGACY_COPIES / late.name).read_bytes(),
                                         b"Late LOG copy\r\n")
                    wrapped = staff.StaffSnapshot(())
                    self.assertEqual(log_backup.backup_all(backup_root, state, wrapped, destination, 1), 0)
                    self.assertEqual(log_backup.git(mirror, "rev-parse", "HEAD"), first)
                    self.assertEqual((backup_root / owner.id / LEGACY_COPIES / "log-old.md").read_bytes(),
                                     b"Original copy\r\n")

                    _ = document.write_bytes(document_bytes)
                    _ = log.write_bytes(b"Second entry\r\n")
                    self.assertEqual(log_backup.backup_all(backup_root, state, live, destination, 1), 0)
                    self.assertEqual(log_backup.backup_all(backup_root, state, live, destination, 1), 0)
                    second = log_backup.git(repository, "rev-parse", "HEAD")
                    self.assertEqual(log_backup.git(repository, "rev-list", "--count", second), "2")
                    for label, source in (("natedev", repository), ("mac", mirror)):
                        restored = root / label
                        _ = log_backup.command("git", "clone", "--quiet", "--no-checkout", str(source), str(restored))
                        for commit, content in ((second, b"Second entry\r\n"), (first, b"First entry\r\n")):
                            with self.subTest(label=label, commit=commit):
                                archive = root / f"{label}-{commit}.tar"
                                _ = log_backup.git(restored, "archive", f"--output={archive}", commit)
                                destination_folder = root / f"{label}-restore-{commit}"
                                destination_folder.mkdir()
                                with tarfile.open(archive) as files:
                                    files.extractall(destination_folder, filter="data")
                                expected = {f"{BACKUP_DOCUMENT_DIRECTORY}/demo-production.md": document_bytes,
                                            "log/LOG.md": content, "notes/review.txt": note.read_bytes(),
                                            "notes/.gitattributes": b"* text eol=lf\n"}
                                self.assertEqual({str(path.relative_to(destination_folder))
                                                  for path in destination_folder.rglob("*") if path.is_file()},
                                                 set(expected))
                                for name, data in expected.items():
                                    self.assertEqual((destination_folder / name).read_bytes(), data)


class MirrorSetupTests(unittest.TestCase):
    def test_mirror_setup_makes_a_private_mirror_that_refuses_rewrites_and_deletes(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            environment = fixture_git_environment(root)
            backups = root / "state" / "backups"
            identity = staff.StaffId("backup-owner")
            mirror = backups / identity / "backup.git"

            def setup(home: Path, relative: str = "state/backups") -> subprocess.CompletedProcess[str]:
                script = log_backup.mirror_setup(shlex.quote(str(home)), PurePosixPath(relative), identity)
                return subprocess.run(("sh", "-c", script), env=environment, capture_output=True, text=True, check=False)

            def push(*arguments: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(("git", "-C", str(work), "push", "--quiet", str(mirror), *arguments),
                                      env=environment, capture_output=True, text=True, check=False)

            for attempt in ("first", "again"):
                with self.subTest(setup=attempt):
                    self.assertEqual(setup(root).returncode, 0)
                    for path in (backups, backups / identity, mirror):
                        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                    settings = {name: log_backup.git(mirror, "config", "--get", name)
                                for name in ("receive.denyNonFastForwards", "receive.denyDeletes",
                                             "receive.autogc", "gc.auto")}
                    self.assertEqual(settings, {"receive.denyNonFastForwards": "true",
                                                "receive.denyDeletes": "true",
                                                "receive.autogc": "false", "gc.auto": "0"})
            work = root / "work"
            _ = subprocess.run(("git", "init", "--quiet", "--initial-branch=main", str(work)),
                               env=environment, check=True)
            first = commit_repository(work, "First", allow_empty=True, env=environment)
            self.assertEqual(push(f"{first}:refs/heads/main").returncode, 0)
            second = commit_repository(work, "Second", allow_empty=True, env=environment)
            self.assertEqual(push(f"{second}:refs/heads/main").returncode, 0)
            with self.subTest(push="rewrite"):
                self.assertNotEqual(push("--force", f"{first}:refs/heads/main").returncode, 0)
            with self.subTest(push="delete"):
                self.assertNotEqual(push("--delete", "refs/heads/main").returncode, 0)
            self.assertEqual(log_backup.git(mirror, "rev-parse", "refs/heads/main"), second)
            for name, linked_part in (("symbolic link", "backups/backup-owner"), ("linked parent", "state")):
                with self.subTest(setup=name):
                    home = root / f"home-{linked_part.replace('/', '-')}"
                    target = home.with_name(home.name + "-elsewhere")
                    target.mkdir()
                    link = home / "state" / linked_part if linked_part != "state" else home / "state"
                    link.parent.mkdir(parents=True)
                    link.symlink_to(target, target_is_directory=True)
                    result = setup(home)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("is a symbolic link", result.stderr)
                    self.assertEqual(list(target.iterdir()), [])

    def test_mirror_setup_passes_no_dashes_to_a_chmod_that_reads_them_as_paths(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            shims = root / "bin"
            shims.mkdir()
            real = shutil.which("chmod")
            assert real is not None
            # The Mac's chmod reads each word after the mode as a path, so "--" fails there.
            chmod = shims / "chmod"
            _ = chmod.write_text(f'#!/bin/sh\nfor word; do [ "$word" != -- ] || exit 1; done\nexec {real} "$@"\n')
            chmod.chmod(0o755)
            environment = {**fixture_git_environment(root), "PATH": f"{shims}:{os.environ['PATH']}"}
            identity = staff.StaffId("backup-owner")
            script = log_backup.mirror_setup(shlex.quote(str(root)), PurePosixPath("state/backups"), identity)
            result = subprocess.run(("sh", "-c", script), env=environment, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "state/backups" / identity / "backup.git/HEAD").is_file())

    def test_a_peer_script_fails_on_its_own_status_while_ssh_exits_zero(self) -> None:
        def peer(arguments: tuple[str, ...], env: object = None) -> subprocess.CompletedProcess[str]:
            del env
            # Run the script here and exit 0, as ssh to the Mac does for every command.
            ran = subprocess.run(("sh", "-c", arguments[-1]), capture_output=True, text=True, check=False)
            return subprocess.CompletedProcess(arguments, 0, ran.stdout, ran.stderr)

        with patch.object(log_backup, "limited", side_effect=peer):
            self.assertEqual(log_backup.on_peer("mac", "echo 12 mirror"), "12 mirror")
            with self.assertRaisesRegex(OSError, "chmod failed"):
                _ = log_backup.on_peer("mac", "set -eu\necho chmod failed >&2\nfalse\necho unreachable")
            with self.assertRaisesRegex(OSError, "log_backup-status=1"):
                _ = log_backup.on_peer("mac", "test -d /no/such/folder && du -sk /")

    def test_the_first_mac_connect_failure_skips_the_other_mac_pushes(self) -> None:
        pushes: list[str] = []

        def git(repository: Path, *arguments: str) -> str:
            if arguments[:1] == ("log",):
                return "tip"
            if arguments[:1] == ("rev-list",):
                return "1"
            if "push" in arguments:
                pushes.append(repository.name)
                raise OSError("ssh: connect to host mac port 22: Connection timed out")
            return ""

        with TemporaryDirectory() as folder:
            root = Path(folder)
            identities = [str(uuid.UUID(int=index)) for index in range(1, 4)]
            for identity in identities:
                (root / identity).mkdir()
            mirror = log_backup.BackupMirror("mac:backup.git", lambda: None)
            peer = log_backup.MacPeer(lambda _identity: mirror, lambda ready: log_backup.MirrorSetup(frozenset(ready), {}),
                                      lambda _identities: "1\tmirror")
            errors = io.StringIO()

            def checkout(identity: staff.StaffId) -> Path:
                return root / identity / "backup"

            with (patch.object(log_backup, "production_backup_root", return_value=root),
                  patch.object(log_backup, "production_backup_checkout", side_effect=checkout),
                  patch.object(log_backup, "_backup_lock", return_value=nullcontext()),
                  patch.object(log_backup, "_copy_legacy_logs"),
                  patch.object(log_backup, "_check_backup_checkout"),
                  patch.object(log_backup, "git", side_effect=git),
                  patch.object(log_backup, "command", return_value="1\tlocal"),
                  redirect_stderr(errors), redirect_stdout(io.StringIO())):
                for identity in identities:
                    (root / identity / "backup" / ".git").mkdir(parents=True)
                result = log_backup.backup_all(root, root / "state", staff.StaffSnapshot(()), peer, 1000)
        self.assertEqual(result, 0)
        self.assertEqual(len(pushes), 1)
        self.assertEqual(errors.getvalue().count("Mac mirror skipped"), 2)

    def test_one_mac_setup_call_and_one_size_call_cover_all_pushes(self) -> None:
        events: list[str] = []

        def git(repository: Path, *arguments: str) -> str:
            if arguments[:1] == ("log",):
                return "tip"
            if arguments[:1] == ("rev-list",):
                return "1"
            if "push" in arguments:
                events.append(f"push {repository.name}")
            return ""

        def prepare(identities: Sequence[staff.StaffId]) -> log_backup.MirrorSetup:
            events.append(f"prepare {len(identities)}")
            return log_backup.MirrorSetup(frozenset(identities), {})

        def measure(identities: Sequence[staff.StaffId]) -> str:
            events.append(f"measure {len(identities)}")
            return "\n".join(f"1\t{identity}" for identity in identities)

        with TemporaryDirectory() as folder:
            published = [(staff.StaffId(f"id{index}"), Path(folder) / f"repository{index}") for index in range(2)]
            peer = log_backup.MacPeer(lambda _identity: log_backup.BackupMirror("mac:backup.git", lambda: None),
                                      prepare, measure)
            with (patch.object(log_backup, "_check_backup_checkout"), patch.object(log_backup, "git", side_effect=git),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(log_backup.publish_all_mac(published, peer, 1000), 0)
        self.assertEqual(events, ["prepare 2", "push repository0", "push repository1", "measure 2"])
        self.assertEqual(output.getvalue(), "mac: 1\tid0\nmac: 1\tid1\n")

    def test_a_failed_setup_stops_only_its_own_push(self) -> None:
        pushes: list[str] = []
        measured: list[Sequence[staff.StaffId]] = []

        def git(repository: Path, *arguments: str) -> str:
            if arguments[:1] == ("log",):
                return "tip"
            if arguments[:1] == ("rev-list",):
                return "1"
            if "push" in arguments:
                pushes.append(repository.name)
            return ""

        with TemporaryDirectory() as folder:
            home = Path(folder)
            root = PurePosixPath("state/backups")
            identities = [staff.StaffId(str(uuid.UUID(int=index))) for index in range(1, 4)]
            (home / root).mkdir(parents=True)
            # The symbolic link check refuses the second setup; the other two still run.
            (home / root / identities[1]).symlink_to(home, target_is_directory=True)

            def prepare(chosen: Sequence[staff.StaffId]) -> log_backup.MirrorSetup:
                script = "\n".join(log_backup.isolated_setup(log_backup.mirror_setup(shlex.quote(folder), root, identity),
                                                             identity) for identity in chosen)
                ran = subprocess.run(("sh", "-c", script), capture_output=True, text=True, check=True)
                return log_backup.read_mirror_setup(ran.stdout)

            def measure(chosen: Sequence[staff.StaffId]) -> str:
                measured.append(chosen)
                return ""

            peer = log_backup.MacPeer(lambda _identity: log_backup.BackupMirror("mac:backup.git", lambda: None),
                                      prepare, measure)
            published = [(identity, home / identity) for identity in identities]
            with (patch.object(log_backup, "_check_backup_checkout"), patch.object(log_backup, "git", side_effect=git),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(log_backup.publish_all_mac(published, peer, 1000), 0)
        self.assertEqual(pushes, [identities[0], identities[2]])
        self.assertEqual(measured, [[identities[0], identities[2]]])
        self.assertIn(f"{identities[1]}: Mac mirror: setup: log_backup: ", errors.getvalue())
        self.assertIn("is a symbolic link", errors.getvalue())

    def test_the_mac_steps_share_one_connection_that_closes_at_the_end(self) -> None:
        commands: list[tuple[str, ...]] = []

        def run(arguments: tuple[str, ...], env: object = None) -> subprocess.CompletedProcess[str]:
            del env
            commands.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, f"\n{log_backup.PEER_STATUS}0\n", "")

        with patch.object(log_backup, "limited", side_effect=run), patch.object(log_backup, "step_timeout", return_value=600):
            with log_backup.shared_connection("mac") as ssh:
                peer = log_backup.mac_peer("mac", ssh)
                identity = staff.StaffId(str(uuid.UUID(int=1)))
                _ = peer.prepare([identity])
                _ = peer.measure([identity])
                mirror = peer.mirror(identity)
                path = next(option for option in ssh if option.startswith("ControlPath="))
                self.assertTrue(Path(path.removeprefix("ControlPath=")).parent.is_dir())
        self.assertEqual(mirror.ssh, ssh)
        self.assertIn("ControlMaster=auto", ssh)
        self.assertIn("ControlPersist=600", ssh)
        self.assertTrue(all(command[:len(ssh)] == ssh for command in commands[:2]))
        self.assertEqual(commands[-1][-3:], ("-O", "exit", "mac"))
        self.assertIn(path, commands[-1])
        self.assertFalse(Path(path.removeprefix("ControlPath=")).parent.exists())

    def test_a_late_hourly_run_alerts_once_and_finishes(self) -> None:
        finished: list[int] = []

        def late(_arguments: list[str]) -> int:
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)
            finished.append(status)
            return status

        before = signal.getsignal(signal.SIGTERM)
        for status in (0, 1):
            finished.clear()
            with (self.subTest(status=status), patch.object(log_backup, "run", side_effect=late),
                  patch.object(log_backup, "alert_failure") as alert, redirect_stderr(io.StringIO()) as stderr):
                self.assertEqual(log_backup.main(["--hourly"]), 1)
                alert.assert_called_once_with()
                self.assertEqual(finished, [status])
                self.assertEqual(signal.getsignal(signal.SIGTERM), before)
                self.assertEqual(stderr.getvalue(), "log_backup: the run passed the notifier time limit\n")

    def test_a_step_past_its_limit_fails_and_ends_its_children(self) -> None:
        with TemporaryDirectory() as folder:
            marker = Path(folder) / "child"
            with (patch.object(log_backup, "step_timeout", return_value=0.2),
                  self.assertRaisesRegex(OSError, "sh passed its 0.2 s limit")):
                _ = log_backup.command("sh", "-c", f"(sleep 0.5; touch {shlex.quote(str(marker))}) & wait")
            time.sleep(0.7)
            self.assertFalse(marker.exists())

    def test_a_term_after_the_run_is_ignored(self) -> None:
        handlers: list[str] = []
        original = signal.signal

        def record(number: int, handler: Callable[[int, FrameType | None], object] | int | None) -> object:
            handlers.append("ignore" if handler == signal.SIG_IGN else "handler")
            return original(number, handler)

        before = signal.getsignal(signal.SIGTERM)
        with (patch.object(log_backup, "run", return_value=0), patch.object(log_backup, "alert_failure") as alert,
              patch("signal.signal", side_effect=record)):
            self.assertEqual(log_backup.main(["--hourly"]), 0)
        alert.assert_not_called()
        self.assertEqual(handlers, ["handler", "ignore", "handler"])
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_a_term_during_the_failure_alert_keeps_the_alert(self) -> None:
        reached: list[str] = []

        def alert() -> None:
            os.kill(os.getpid(), signal.SIGTERM)
            reached.append("after TERM")

        with patch.object(log_backup, "run", return_value=1), patch.object(log_backup, "alert_failure", side_effect=alert):
            self.assertEqual(log_backup.main(["--hourly"]), 1)
        self.assertEqual(reached, ["after TERM"])

    def test_the_failure_alert_follows_the_config_and_a_config_fault_keeps_the_failure(self) -> None:
        holder = duty_holder_fixture(staff.Duty.BACKUP_ALERTS)
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"CONF_DIR": folder}),
              staff.supplied_snapshot(staff.StaffSnapshot((holder,)))):
            _ = write_config_fixture(conf.path("production_backup"),
                                     "failure_alert_recipient=backup-alerts\nfailure_alert_repeat_minutes=7\n")
            arguments = log_backup.failure_alert()
        self.assertIn("--program", arguments)
        self.assertEqual(arguments[arguments.index("--to") + 1], f"staff:{holder.id}")
        self.assertEqual(arguments[arguments.index("--repeat-minutes") + 1], "7")
        with (patch.object(log_backup, "run", return_value=1),
              patch.object(conf, "read", side_effect=ValueError("no production_backup.conf")),
              patch.object(log_backup, "limited") as send, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(log_backup.main(["--hourly"]), 1)
        send.assert_not_called()
        self.assertIn("no production_backup.conf", errors.getvalue())

    def test_failed_hourly_run_alerts_the_configured_session(self) -> None:
        holder = duty_holder_fixture(staff.Duty.BACKUP_ALERTS)
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((holder,))))
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": folder}))
        _ = write_config_fixture(Path(folder) / "production_backup.conf", "failure_alert_recipient=backup-alerts\n")
        sent: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            sent.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, "", "")

        for arguments, status, alerts in ((["--hourly"], 1, 1), (["--hourly"], 0, 0), (["demo"], 1, 0)):
            with (self.subTest(arguments=arguments, status=status),
                  patch.object(log_backup, "run", return_value=status),
                  patch.object(log_backup, "limited", side_effect=send)):
                sent.clear()
                self.assertEqual(log_backup.main(arguments), status)
                self.assertEqual(len(sent), alerts)
                if alerts:
                    self.assertEqual(sent[0][2:], log_backup.failure_alert())
                    self.assertEqual(sent[0][3], f"staff:{holder.id}")
                    self.assertTrue(sent[0][1].endswith("scripts/message/send.py"))

    def test_hourly_failures_share_the_alert_repeat_window(self) -> None:
        holder = duty_holder_fixture(staff.Duty.BACKUP_ALERTS)
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((holder,))))
        with short_socket_directory() as folder, socket.socket(socket.AF_UNIX) as listener:
            root = Path(folder)
            socket_path = root / "cc-socks" / f"{os.getpid()}.sock"
            socket_path.parent.mkdir()
            listener.bind(str(socket_path))
            recipient = f"uds:{socket_path}"
            state = root / "state"
            message_state = state / "message"
            sessions = root / "sessions"
            sessions.mkdir()
            conversation = fixture_runtime_id("backup-fixture")
            started = process_start(os.getpid())
            assert started
            owner = unit_lookup.ProvedLiveUnit(
                unit_lookup.LiveClaude("backup-fixture", conversation, str(socket_path), os.getpid()),
                session_staff.ProvedProcessGeneration(os.getpid(), started))
            _ = (sessions / f"{os.getpid()}.json").write_text(json.dumps({
                "pid": os.getpid(), "sessionId": conversation, "name": "backup-fixture",
                "messagingSocketPath": str(socket_path), "procStart": started,
                "updatedAt": 1, "formerNames": [],
            }))
            staff_file = root / "staff.json"
            _ = staff_file.write_text('{"schema": 2, "rows": []}\n', encoding="utf-8")
            environment = {"HOME": str(root), "XDG_STATE_HOME": str(state), "CONF_DIR": str(root / "conf"),
                           "NOTIFIER_SESSIONS_DIR": str(sessions), "NOTIFY_STATE_DIR": str(state / "notify"),
                           "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", "CODEX_HOME": str(root / "codex")}
            _ = write_config_fixture(root / "conf/production_backup.conf",
                                     "failure_alert_recipient=backup-alerts\nfailure_alert_repeat_minutes=1440\n")
            write_session_retries_fixture(root / "conf")
            for name in ("codex_daemon", "machines", "send", "send_repeat_guard", "user_zone"):
                _ = write_config_fixture(root / f"conf/{name}.conf")
            outcomes: list[send.Outcome] = []

            def send_alert(arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
                self.assertEqual(Path(arguments[1]).resolve(), Path(send.__file__).resolve())
                self.assertEqual(arguments[2:4], ("--to", f"staff:{holder.id}"))
                options = send.parse(["--to", recipient, *arguments[4:], "--here"])
                result = send.send(options)
                self.assertIn(result.outcome, ("sent", "skipped"), result.detail)
                outcomes.append(result.outcome)
                return subprocess.CompletedProcess(arguments, send.EXIT[result.outcome], result.detail, "")

            start = datetime(2026, 1, 1, tzinfo=UTC)
            with (patch.dict(os.environ, environment), isolated_staff_file(staff_file, environment),
                  patch.object(unit_lookup, "checked_conversation", return_value=owner),
                  patch.object(send, "STATE", message_state), patch.object(send, "SESSIONS", sessions),
                  patch.object(send, "relay", return_value=send.Result("sent", "fixture recipient")) as delivered,
                  patch.object(log_backup, "production_backup_root", side_effect=OSError("fixture backup failure")),
                  patch.object(log_backup, "limited", side_effect=send_alert), redirect_stderr(io.StringIO()) as errors):
                for minutes, deliveries in ((0, 1), (60, 1), (1441, 2)):
                    with self.subTest(minutes=minutes), patch.object(send, "now", return_value=start + timedelta(minutes=minutes)):
                        self.assertEqual(log_backup.main(["--hourly"]), 1)
                        self.assertEqual(delivered.call_count, deliveries, errors.getvalue())
            self.assertEqual(outcomes, ["sent", "skipped", "sent"])
