"""Check that the unused-folder sweep handles finished worktree output, and prove it in the platform sandbox."""
from __future__ import annotations

import errno
import hashlib
import fcntl
import io
import json
import math
import os
import pwd
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import ClassVar, cast, override
from unittest import mock
from uuid import uuid4

from scripts.agents import staff_folders
from scripts.agents.remote import local_machine
from scripts.alerts import switch
from scripts.buildlog import filesystem
from scripts.build_hold import build_hold, cargo_folder
from scripts.build_hold.shared_state_defaults import ssh_hold_target
from scripts.build_queue.queue_view_test_support import publish_queue_view
from scripts.direct import verify_target
from scripts.lib import checkout_safety, equal_changes, folder_publication, output_sweep_request
from scripts.lib import build_copies, build_folder_lock, build_folders, conf, finished_output, git_files, machines, removal_guard
from scripts.lib import judged_outputs, removal_approval, removal_proof, scratch, session_folder, target_leftovers
from scripts.lib.build_copies_test_support import interrupt_copy_after_staging, private_copy_config, record_legacy_worktree
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.removal_bwrap_test_support import (
    HOLD, LINUX_CHECKOUT, ProvedRule, RemovalSandbox, approval_fault_line, inventory, proved_build_output, set_removal_mode,
)
from scripts.lint import aws_package_sweep, base_sweep, picture_sweep, session_sweep, sweep, tmp_sweep
from scripts.message import session_send
from scripts.lib.berth_test_support import write_unconfigured_berth
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_removal_bwrap import CANARY
from scripts.mac_test import floor_claims
from scripts.production import duty_alert, retired_units, staff
from scripts.production.staff_test_support import duty_holder_fixture, fixture_member, isolated_staff_file
from scripts.worktree import finished_worktrees, settings_template, worktree_records, worktrees
from scripts.worktree.settings_template_test_support import copy_settings_template

HOLD_LINE = ("lint sweep: a build hold is in force (hana); this sweep does not start, "
             "and the next timer sweep covers all repositories\n")

# This exceeds the highest assignable PID on Linux and macOS.
FIRST_FIXTURE_PID = 2**22


def output(build: Path, name: str, repo: str = "proof", unit: str = "unit") -> Path:
    path = build / repo / unit / name
    (path / "debug").mkdir(parents=True)
    built = path / "debug" / "output.d"
    _ = built.write_text(CANARY)
    os.utime(built, (0, 0))
    return path


def private_mac_process_reads() -> AbstractContextManager[mock.Mock]:
    """Supply process data for lsof and ps in the sweep."""
    def read(args: Sequence[str] | str, **_options: object) -> object:
        if args == finished_output.MAC_BUILD_PS:
            return subprocess.CompletedProcess(args, 0, f"{FIRST_FIXTURE_PID} 0 launchd\n", "")
        if args and args[0] == tmp_sweep.LSOF[0]:
            return subprocess.CompletedProcess(args, 0, f"p{FIRST_FIXTURE_PID}\nfcwd\nn/\n", "")
        return cast(object, mock.DEFAULT)

    return mock.patch.object(subprocess, "run", wraps=subprocess.run, side_effect=read)


class FinishedFolderTests(unittest.TestCase):
    base: Path = Path()
    build: Path = Path()
    worktrees: Path = Path()
    proc: Path = Path()
    assessed: list[tuple[Path, str]] = []

    @override
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-"))).resolve()
        self.worktrees = self.base / "worktrees"
        environment = config_environment(self.base / "config")
        environment["WORKTREES_STATE_DIR"] = str(self.base / "assignment-state")
        environment["BUILD_HOLD_DIR"] = str(self.base / "holders")
        environment["BUILD_HOLD_RELEASE_DIR"] = str(self.base / "release")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.worktrees}\nremoval.mode=report\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**environment, "HOME": str(self.base)})))
        self.build = build_folders.build_root()
        self.assessed = []
        staff_file = self.base / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        _ = self.enterContext(isolated_staff_file(staff_file, {}))
        self.proc = self.base / "proc"
        self.proc.mkdir()
        _ = self.enterContext(mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)))
        _ = self.enterContext(private_mac_process_reads())
        _ = self.enterContext(mock.patch.object(sweep, "mac_sweep_proved", return_value=True))
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_fault", return_value=""))
        _ = self.enterContext(proved_build_output())

    def test_removal_log_reports_a_non_utf8_folder_without_stopping(self) -> None:
        folder = os.fsdecode(b"/scratch/name-\xff")
        with (mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.base / "log")}),
              redirect_stderr(io.StringIO()) as errors):
            self.assertFalse(finished_output.record_sweep_removal(folder, "ended session scratch", 42, "whole", time.time()))
        self.assertIn(b"could not record removal of /scratch/name-\\udcff", errors.getvalue().encode())

    def assess(self, guard: removal_guard.RemovalGuard, path: Path,
               plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
               uses: Mapping[str, sweep.TargetUse] | None = None, *,
               check_use: Callable[
                   [Path, removal_guard.RemovalGuard, Mapping[str, sweep.TargetUse] | None], str,
               ] = finished_output.form_folder_use,
               on_failure: Callable[[Path, finished_output.SweepFailure], None]
               = finished_output.ignore_sweep_failure) -> None:
        del guard, plan, uses, on_failure
        self.assertTrue(callable(check_use))
        self.assessed.append((path, reason))

    def sweep(self, guard: object = None) -> str:
        text = io.StringIO()
        read = (mock.patch.object(removal_guard, "read", side_effect=guard) if isinstance(guard, Exception)
                else mock.patch.object(removal_guard, "read", return_value=guard))
        with read, mock.patch.object(finished_output, "assess_whole_folder", self.assess), redirect_stdout(text):
            self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=conf.read("lint")), 0)
        return text.getvalue()

    def old_output(self, name: str = "work", *, repo: str = "proof") -> tuple[Path, Path]:
        source = self.worktrees / repo / "unit" / name
        source.mkdir(parents=True)
        path = output(self.build, name, repo=repo)
        (source / "target").symlink_to(path, target_is_directory=True)
        stamp = path / build_folders.COPY_USE_STAMP
        stamp.touch()
        os.utime(stamp, (0, 0))
        with build_folders.folder_removal_lease(path, create=True):
            pass
        return source, path

    def test_git_work_near_the_top_keeps_a_folder_before_its_locks_and_walks(self) -> None:
        """List 2901: 18 folders with Git work took 240 s of a 592 s sweep, because only the last walk found it."""
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        plain = output(self.build, "plain")
        guard = removal_guard.read(
            build_top=self.build, names=removal_guard.KnownNames(frozenset({"proof"}), frozenset({"unit"})),
            mount_reader=lambda: (Path("/"), self.build))

        def check(path: Path) -> finished_output.AssessedFolder | removal_guard.Kept:
            return finished_output.check_whole_folder(
                guard, path, removal_guard.ListMode.PRINT_ONLY, "idle build folder", check_use=lambda path, guard: "")

        for name, place, near in (("top", ".git", True), ("temporary", "tmp/templates/pair/repository/.git", True),
                                  ("deep", "work/repository/.git", False)):
            with self.subTest(name=name):
                path = output(self.build, name)
                (path / place).mkdir(parents=True)
                with (mock.patch.object(finished_output, "form_folder_locks",
                                        wraps=finished_output.form_folder_locks) as locks,
                      self.assertRaisesRegex(removal_guard.ChangedEntry, "^the folder contains Git metadata$")):
                    _ = check(path)
                self.assertEqual(locks.called, not near)
        (plain / "tmp/empty").mkdir(parents=True)
        (plain / "tmp/link").symlink_to(self.build / "proof/unit/top", target_is_directory=True)
        self.assertIsInstance(check(plain), finished_output.AssessedFolder)

    def test_a_stop_signal_ends_a_folder_walk_and_the_later_steps(self) -> None:
        """List 2901: the sweep was killed 90 s after its stop signal, while it walked folders or sent notices."""
        _, path = self.old_output()
        copy = output(self.build, "1")
        parts = path / "parts"
        for name in ("a", "b"):
            (parts / name).mkdir(parents=True)
            _ = (parts / name / "output").write_text(CANARY)
        mount_id = removal_guard.mount_id
        walked: list[int] = []

        def signaled(descriptor: int) -> str:
            walked.append(descriptor)
            signal.raise_signal(signal.SIGTERM)
            return mount_id(descriptor)

        def walk(*_args: object, **_options: object) -> tuple[int, int]:
            with (mock.patch.object(removal_guard, "mount_id", side_effect=signaled),
                  self.assertRaisesRegex(removal_guard.WalkStopped, "a stop signal")):
                _ = removal_guard.survey(parts)
            return 0, 0

        def judged(*_args: object, on_assess: Callable[[Path], None], **_options: object,
                   ) -> finished_output.FinishedBuildFolders:
            on_assess(copy)
            return finished_output.FinishedBuildFolders(numbered_copies=(finished_output.FinishedNumberedCopy(copy),))

        with (mock.patch.object(finished_output, "finished_build_folders", side_effect=judged),
              mock.patch.object(sweep, "sweep_leftover_parts", side_effect=walk),
              mock.patch.object(finished_output, "assess_finished_numbered_copy") as assess):
            printed = self.sweep()
        self.assertEqual(len(walked), 1)
        assess.assert_not_called()
        self.assertTrue((parts / "a/output").is_file())
        self.assertRegex(printed, r"(?m)^sweep steps: ")
        self.assertIn("sweep notices stopped: a stop signal\n", printed)

    def publish_empty_queue(self) -> None:
        """Select a private build log with the fresh view of an empty queue."""
        build_log = self.base / "buildlog"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(build_log)})))
        publish_queue_view(build_log)

    def finished_output_for_removal(self) -> Path:
        folder, = self.finished_outputs_for_removal("proof")
        return folder

    def finished_outputs_for_removal(self, *repositories: str) -> tuple[Path, ...]:
        for repository in repositories:
            (self.worktrees / repository / "unit").mkdir(parents=True)
        folders = tuple(output(self.build, "gone", repo=repository) for repository in repositories)
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        names = removal_guard.KnownNames(frozenset(repositories), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        _ = self.enterContext(mock.patch.object(removal_guard, "read", return_value=guard))
        self.publish_empty_queue()
        _ = self.enterContext(mock.patch.object(finished_output, "form_folder_use", partial(
            finished_output.form_folder_use, check_hold=lambda _: False,
            read_linux_uses=partial(finished_output.process_uses, proc=str(self.proc)),
        )))
        return folders

    def repositories_for_removal(self) -> tuple[tuple[Path, Path], tuple[Path, Path]]:
        """Give two main checkouts, each with a finished output folder that a sweep removes."""
        proof, other = self.finished_outputs_for_removal("proof", "other")
        settings = ["removal.mode=remove"]
        for name in ("proof", "other"):
            checkout = self.base / name
            _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
            _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                                f"git@example.invalid:group/{name}.git"], check=True, timeout=30)
            settings.append(f"main_checkout.{name}={checkout}")
        _ = write_config_fixture(conf.path("build_folders"), "\n".join(settings) + "\n")
        _ = self.enterContext(mock.patch.object(
            sweep, "process_uses", partial(finished_output.process_uses, proc=str(self.proc))))
        return (self.base / "proof", proof), (self.base / "other", other)

    def start_build_hold(self) -> Path:
        """Start a hold of the selected target, and give its holder file."""
        directory = build_hold.holder_directory()
        self.assertTrue(directory.is_relative_to(self.base))
        with mock.patch.object(build_hold, "start_recorder"):
            _ = build_hold.start_hold(directory, build_hold.HolderIdentity("hana", "hana"), "fixture",
                                      build_hold.NoReleaseEta(), datetime.now(UTC))
        return build_hold.holder_path(directory, "hana")

    def hold_sweep_lock(self) -> io.TextIOWrapper:
        """Hold the sweep lock, as another sweep does. Close the file to end that sweep."""
        lock_path = tmp_sweep.state_dir() / sweep.UNUSED_FOLDER_SWEEP_LOCK
        self.assertTrue(lock_path.is_relative_to(self.base))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        running = self.enterContext(lock_path.open("a"))
        fcntl.flock(running, fcntl.LOCK_EX)
        return running

    def run_unused_folders(self, *arguments: str) -> str:
        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(sweep.main(["--unused-folders", *arguments]), 0, printed.getvalue())
        return printed.getvalue()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_sweep_that_starts_in_a_build_hold_prints_one_line_and_reads_no_folder(self) -> None:
        (checkout, folder), _ = self.repositories_for_removal()
        _ = self.start_build_hold()
        for arguments in ((), ("--repo", str(checkout))):
            with (self.subTest(arguments=arguments),
                  mock.patch.object(sweep, "take_unused_folder_lock") as take_lock,
                  mock.patch.object(sweep, "assess_unused_folders", wraps=sweep.assess_unused_folders) as assess):
                self.assertEqual(self.run_unused_folders(*arguments), HOLD_LINE)
                take_lock.assert_not_called()
                assess.assert_not_called()
                self.assertTrue(folder.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_one_sweep_after_a_build_hold_covers_each_repository_left_out(self) -> None:
        repositories = self.repositories_for_removal()
        holder = self.start_build_hold()
        for checkout, folder in repositories:
            self.assertEqual(self.run_unused_folders("--repo", str(checkout)), HOLD_LINE)
            self.assertTrue(folder.is_dir())
        holder.unlink()
        printed = self.run_unused_folders()
        for _, folder in repositories:
            self.assertFalse(folder.exists(), printed)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_hold_of_the_mac_does_not_stop_the_sweep(self) -> None:
        (_, folder), _ = self.repositories_for_removal()
        with ssh_hold_target("mac"):
            self.assertTrue(self.start_build_hold().is_file())
        printed = self.run_unused_folders()
        self.assertNotIn(HOLD_LINE, printed)
        self.assertFalse(folder.exists(), printed)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_build_hold_that_starts_in_the_lock_wait_stops_the_sweep(self) -> None:
        (_, folder), _ = self.repositories_for_removal()
        running = self.hold_sweep_lock()

        def start_hold_and_end_the_running_sweep(_seconds: float) -> None:
            _ = self.start_build_hold()
            running.close()

        with (mock.patch.object(time, "sleep", side_effect=start_hold_and_end_the_running_sweep),
              mock.patch.object(sweep, "assess_unused_folders", wraps=sweep.assess_unused_folders) as assess):
            printed = self.run_unused_folders()
        self.assertEqual(printed, "lint sweep: another unused-folder sweep runs; this sweep waits for it\n" + HOLD_LINE)
        assess.assert_not_called()
        self.assertTrue(folder.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_build_hold_that_starts_after_the_assessment_starts_does_not_stop_the_sweep(self) -> None:
        (_, folder), _ = self.repositories_for_removal()

        def start_hold(*_args: object, **_options: object) -> object:
            _ = self.start_build_hold()
            return cast(object, mock.DEFAULT)

        with mock.patch.object(finished_output, "finished_build_folders",
                               wraps=finished_output.finished_build_folders, side_effect=start_hold):
            printed = self.run_unused_folders()
        self.assertTrue(build_hold.holder_path(build_hold.holder_directory(), "hana").is_file())
        self.assertNotIn(HOLD_LINE, printed)
        self.assertFalse(folder.exists(), printed)

    def process(self, pid: int, *, uid: int, cwd: Path, capabilities: int = 0) -> Path:
        process = self.proc / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "cwd").symlink_to(cwd)
        _ = (process / "maps").write_text("")
        _ = (process / "status").write_text(
            f"State:\tS\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nCapPrm:\t{capabilities:016x}\nThreads:\t1\n")
        return process

    def unreadable_cwd(self, process: Path) -> AbstractContextManager[object]:
        readlink = os.readlink
        cwd = os.fsencode(process / "cwd")

        def read[Name: (bytes, str)](path: Name, *, dir_fd: int | None = None) -> Name:
            if os.fsencode(path) == cwd:
                raise PermissionError(errno.EACCES, "permission denied")
            return readlink(path, dir_fd=dir_fd)

        return mock.patch.object(os, "readlink", read)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_an_unreadable_process_of_another_user_does_not_keep_the_finished_folder(self) -> None:
        folder = self.finished_output_for_removal()
        process = self.process(1, uid=os.geteuid() + 1, cwd=Path("/"))
        with self.unreadable_cwd(process):
            self.assertEqual(finished_worktrees.remove_output(folder), "")
        self.assertFalse(folder.exists())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_process_of_the_current_user_keeps_the_finished_folder(self) -> None:
        folder = self.finished_output_for_removal()
        _ = self.process(17, uid=os.geteuid(), cwd=folder)
        self.assertEqual(finished_worktrees.remove_output(folder), f"pid 17 {tmp_sweep.WORKS_IN} {folder}")
        self.assertTrue(folder.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_an_unreadable_process_of_the_current_user_does_not_keep_the_finished_folder(self) -> None:
        folder = self.finished_output_for_removal()
        process = self.process(17, uid=os.geteuid(), cwd=Path("/"))
        with self.unreadable_cwd(process):
            scan = tmp_sweep.removal_process_paths(str(folder))
            assert isinstance(scan, tmp_sweep.ProcessUsesKnown)
            self.assertEqual(scan.unreadable_cwd_pids, (17,))
            self.assertEqual(scan.unreadable_process_pids, (17,))
            self.assertEqual(finished_worktrees.remove_output(folder), "")
        self.assertFalse(folder.exists())

    def test_a_worktree_release_keeps_an_output_with_test_repositories_of_cargo_berth(self) -> None:
        folder = self.finished_output_for_removal()
        (folder / removal_guard.TEST_REPOSITORIES / "suite-0123/template/4567/.git").mkdir(parents=True)
        with build_folders.authorized_removal_parent(folder) as parent:
            result = finished_output.remove_finished_output(folder, parent=parent)
        self.assertEqual(result, removal_guard.Kept(removal_guard.GIT_METADATA))
        self.assertTrue(folder.is_dir())

    def test_finish_keeps_an_output_with_a_file_of_a_person_and_tells_what_to_do(self) -> None:
        folder = self.finished_output_for_removal()
        place = self.base / "saved"
        for name in PERSON_FILES.values():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(CANARY)
        self.assertEqual(
            finished_worktrees.remove_output(folder),
            "no build tool makes these names: debug/notes.md, shots, test-runs/times.txt, tmp/times.wN8te6wh, "
            + "x86_64-unknown-linux-gnu/debug/notes.md")
        kept = finished_worktrees.finish(folder, accept_equal_changes=True)
        assert isinstance(kept, worktrees.Kept)
        self.assertTrue(kept.reason.endswith(
            f"/notes.md. Move them out of the build output, then run worktrees.py finish {folder.resolve()} again."), kept.reason)
        for name in PERSON_FILES.values():
            self.assertEqual((folder / name).read_text(), CANARY)
            (place / name).parent.mkdir(parents=True)
            _ = (folder / name).rename(place / name)
        (folder / "shots").rmdir()
        self.assertEqual(finished_worktrees.remove_output(folder), "")
        self.assertFalse(folder.exists())

    def test_a_file_of_a_person_that_comes_after_the_last_walk_keeps_the_output(self) -> None:
        folder = self.finished_output_for_removal()
        notes = folder / "tmp/notes.md"
        verify = removal_guard.ListedEntry.verify

        def verify_then_write(row: removal_guard.ListedEntry, checked: removal_guard.CheckedEntry) -> None:
            verify(row, checked)
            notes.parent.mkdir()
            _ = notes.write_text(CANARY)

        with mock.patch.object(removal_guard.ListedEntry, "verify", verify_then_write):
            reason = finished_worktrees.remove_output(folder)
        assert isinstance(reason, str)
        self.assertIn("no build tool makes these names: tmp/notes.md", reason)
        self.assertEqual(notes.read_text(), CANARY)

    def test_the_names_that_build_tools_make_do_not_keep_an_output(self) -> None:
        folder = output(self.build, "gone")
        run, tool = folder / "test-runs/rz1z52wpg", folder / "queue-place"
        for path in (run, tool, folder / "gate-test-runs/r0123_abc", folder / "tmp/cargo-berth-templates/suite",
                     folder / "tmp/tmp.wN8te6whAb", folder / "debug/proof.dSYM/Contents", folder / "debug/deps",
                     folder / "x86_64-unknown-linux-gnu/release/incremental", folder / "mend-analyzing",
                     folder / "tmp/ticket-extension/debug/deps", folder / "hang-records"):
            path.mkdir(parents=True)
        for path in (run.with_name("rz1z52wpg.lock"), run / "merge.log", tool / "admit-wait.request",
                     folder / "queue-place.lock", folder / "queue-place.lease.json", folder / "hang-records/1.txt",
                     folder / "tmp/ticket-extension/CACHEDIR.TAG"):
            _ = path.write_text(CANARY)
        for name in ("tmp/tmp.wN8te6whAc", "debug/.cargo-lock"):
            (folder / name).touch()
        for name, start in (("proof", b"\x7fELF\2\1"), ("libproof.a", b"!<arch>\n"), ("libproof.rmeta", b"rust\0\0\0"),
                            ("proof-mac", b"\xcf\xfa\xed\xfe")):
            _ = (folder / "debug" / name).write_bytes(start + b"more")
        (folder / "debug/linked.dSYM").symlink_to("deps/linked.dSYM")
        self.assertEqual(finished_output.unknown_output_names(folder), ())
        # The removal of an unused output of an open worktree never took these names.
        self.assertEqual(finished_output.unknown_output_names(folder, idle=True), (
            "gate-test-runs", "hang-records", "queue-place", "queue-place.lease.json", "queue-place.lock"))
        # A file of a person in the output of a test is seen too.
        notes = folder / "tmp/ticket-extension/notes.md"
        _ = notes.write_text(CANARY)
        self.assertEqual(finished_output.unknown_output_names(folder), ("tmp/ticket-extension",))
        notes.unlink()
        # A lock with no lease beside it is not a lock of a tool run.
        _ = (folder / "uv.lock").write_text(CANARY)
        self.assertEqual(finished_output.unknown_output_names(folder), ("uv.lock",))

    def test_a_lint_copy_that_comes_after_the_last_walk_keeps_the_output(self) -> None:
        folder = self.finished_output_for_removal()
        copy = folder / "package/verify-lint-copy"
        verify = removal_guard.ListedEntry.verify

        def verify_then_copy(row: removal_guard.ListedEntry, checked: removal_guard.CheckedEntry) -> None:
            verify(row, checked)
            copy.mkdir(parents=True)

        with mock.patch.object(removal_guard.ListedEntry, "verify", verify_then_copy):
            self.assertEqual(finished_worktrees.remove_output(folder), finished_output.LINT_COPY_REASON)
        self.assertTrue(copy.is_dir())

    def test_only_a_lint_copy_or_an_unreadable_folder_keeps_an_output(self) -> None:
        folder = output(self.build, "gone")
        package = folder / "target/package"
        self.assertEqual(finished_output.lint_copy_keep(folder), "")
        (package / "proof-0.1.0").mkdir(parents=True)
        (folder / "package").symlink_to(self.base / "linked")
        (self.base / "linked/verify-lint-copy").mkdir(parents=True)
        self.assertEqual(finished_output.lint_copy_keep(folder), "")
        for parent in ("alt/target", "x86_64-unknown-linux-gnu/target"):
            with self.subTest(parent=parent):
                copy = folder / parent / "package/verify-lint-copy"
                copy.mkdir(parents=True)
                self.assertEqual(finished_output.lint_copy_keep(folder), finished_output.LINT_COPY_REASON)
                copy.rmdir()
        package.chmod(0)
        self.addCleanup(package.chmod, 0o700)
        self.assertRegex(finished_output.lint_copy_keep(folder), "^cannot look for a lint copy: .*Permission denied")

    def kernel_hidden_process(self, folder: Path) -> Path:
        (self.proc / "self").mkdir()
        _ = (self.proc / "self/status").write_text(f"CapPrm:\t0000000000000000\nNSpid:\t{os.getpid()}\n")
        process = self.process(17, uid=os.geteuid(), cwd=folder, capabilities=1)
        _ = (process / "comm").write_text("fixture-capable\n")
        return process

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_hand_check_and_removal_ignore_a_kernel_hidden_process(self) -> None:
        folder = self.finished_output_for_removal()
        process = self.kernel_hidden_process(folder)
        with self.unreadable_cwd(process):
            scan = tmp_sweep.removal_process_paths(str(folder))
            assert isinstance(scan, tmp_sweep.ProcessUsesKnown)
            self.assertEqual(scan.kernel_hidden, (tmp_sweep.KernelHiddenProcess(17, "fixture-capable"),))
            with redirect_stdout(printed := io.StringIO()):
                self.assertEqual(sweep.main(["hand-check", str(folder)]), 0)
            self.assertIn(f"may remove {folder}", printed.getvalue())
            self.assertTrue(folder.is_dir())
            self.assertEqual(finished_worktrees.remove_output(folder), "")
        self.assertFalse(folder.exists())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_finished_sweep_and_hand_check_keep_a_folder_used_by_a_readable_process(self) -> None:
        free = self.finished_output_for_removal()
        busy = output(self.build, "busy")
        process = self.kernel_hidden_process(free)
        _ = self.process(18, uid=os.geteuid(), cwd=busy)
        with self.unreadable_cwd(process):
            _ = self.sweep()
            with redirect_stdout(printed := io.StringIO()):
                self.assertEqual(sweep.main(["hand-check", str(busy)]), 1)
            self.assertIn(f"pid 18 {tmp_sweep.WORKS_IN} {busy}", printed.getvalue())
        self.assertEqual(self.assessed, [(free, finished_output.FINISHED_REASON)])
        self.assertTrue(busy.is_dir())

    def check_sweep_ignores_unreadable_pid(self, argv: list[str]) -> None:
        folder = self.finished_output_for_removal()
        busy = output(self.build, "busy")
        process = self.process(17, uid=os.geteuid(), cwd=folder)
        _ = self.process(18, uid=os.geteuid(), cwd=busy)
        _ = write_config_fixture(conf.path("build_folders"), "removal.mode=remove\n")
        with (self.unreadable_cwd(process), redirect_stdout(printed := io.StringIO()),
              mock.patch.object(sweep, "process_uses", partial(finished_output.process_uses, proc=str(self.proc)))):
            scan = tmp_sweep.removal_process_paths(str(self.build) + os.sep)
            assert isinstance(scan, tmp_sweep.ProcessUsesKnown)
            self.assertEqual(scan.unreadable_process_pids, (17,))
            self.assertEqual(sweep.main(argv), 0, printed.getvalue())
        self.assertFalse(folder.exists(), printed.getvalue())
        self.assertIn(f"removed {str(folder)!r}", printed.getvalue())
        self.assertIn(f"pid 18 {tmp_sweep.WORKS_IN} {busy}", printed.getvalue())
        self.assertTrue(busy.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_system_sweep_removes_finished_output_with_unreadable_pid(self) -> None:
        self.check_sweep_ignores_unreadable_pid(["--unused-folders"])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_nightly_sweep_removes_finished_output_with_unreadable_pid(self) -> None:
        with (mock.patch.object(sweep, "sweep_scratch_folders", return_value=0),
              mock.patch.object(switch, "allowed", return_value=False)):
            self.check_sweep_ignores_unreadable_pid(["--unused-folders", "--all-machines"])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_a_zombie_with_root_owned_descriptors_does_not_keep_the_folder(self) -> None:
        folder = self.finished_output_for_removal()
        process = self.process(17, uid=os.geteuid(), cwd=folder)
        status = process / "status"
        _ = status.write_text(status.read_text().replace("State:\tS", "State:\tZ"))
        (process / "task/17").mkdir(parents=True)
        scandir = os.scandir

        def read(path: Path | str | int) -> Iterator[os.DirEntry[str]]:
            if path in (process / "fd", str(process / "fd")):
                raise PermissionError("the zombie fd directory is root-owned")
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=read):
            self.assertEqual(tmp_sweep.removal_process_paths(str(folder)), tmp_sweep.ProcessUsesKnown([]))
            self.assertEqual(finished_worktrees.remove_output(folder), "")
        self.assertFalse(folder.exists())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_removal_checks_for_a_process_that_starts_after_assessment(self) -> None:
        folder = self.finished_output_for_removal()
        publish = removal_guard.RemovalList.publish

        def publish_with_holder(plan: removal_guard.RemovalList) -> Path:
            path = publish(plan)
            _ = self.process(17, uid=os.geteuid(), cwd=folder)
            return path

        with mock.patch.object(removal_guard.RemovalList, "publish", publish_with_holder):
            reason = finished_worktrees.remove_output(folder)
        self.assertEqual(reason, f"pid 17 {tmp_sweep.WORKS_IN} {folder}")
        self.assertTrue(folder.is_dir())

    def test_nested_sessions_and_producers_protect_verified_main_output_without_a_link(self) -> None:
        checkout = self.base / "proof-main"
        checkout.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "git@example.invalid:group/proof.git"], check=True, timeout=30)
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(config, f"roots.workspace={self.worktrees}\nmain_checkout.proof={checkout}\n")
        main = self.build / "proof/main"
        main.mkdir(parents=True)
        (main / build_folders.COPY_USE_STAMP).touch()
        os.utime(main / build_folders.COPY_USE_STAMP, (0, 0))
        launch = checkout / "subdir"
        launch.mkdir()
        self.assertEqual(cargo_folder.assigned_output(launch), cargo_folder.LinkedOutput(main))
        home = staff.SessionHome(self.base)
        for kind in ("session", "producer"):
            with self.subTest(kind=kind):
                identity = str(uuid4())
                if kind == "session":
                    _ = staff.create_session("root-fixture", identity,
                                            staff.SessionLaunchFolder(local_machine(), launch), home)
                else:
                    _ = staff.ensure("producer", name="producer-fixture", runtime_id=identity,
                                     worktree=staff.PresentWorktree(local_machine(), launch))
                self.assertIn(build_folders.PublicationName(self.build, main),
                              build_folders.checkout_publication_names(launch))
                self.assertEqual(finished_output.staff_home_output_use(main, self.build),
                                 finished_output.STAFF_HOME_OUTPUT)
                self.assertNotIn(f"{main} (sweep, expired build folder)", self.sweep())
                self.assertFalse((checkout / "target").exists())
                _ = Path(os.environ["STAFF_FILE"]).write_text(staff.StaffSnapshot(()).encode())

    def test_nested_session_holds_and_protects_both_target_links(self) -> None:
        checkout = self.base / "unregistered-checkout"
        checkout.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
        launch = checkout / "subdir"
        launch.mkdir()
        for directory, name in ((checkout, "checkout-target"), (launch, "launch-target")):
            path = output(self.build, name)
            (directory / "target").symlink_to(path, target_is_directory=True)
        names = build_folders.checkout_publication_names(launch)
        _ = staff.create_session("nested-fixture", str(uuid4()),
                                 staff.SessionLaunchFolder(local_machine(), launch), staff.SessionHome(self.base))
        for name in ("checkout-target", "launch-target"):
            with self.subTest(link=name):
                path = self.build / "proof/unit" / name
                self.assertIn(build_folders.PublicationName(self.build, path), names)
                self.assertEqual(finished_output.staff_home_output_use(path, self.build),
                                 finished_output.STAFF_HOME_OUTPUT)

    def test_expired_output_with_a_live_child_cwd_stays(self) -> None:
        _source, path = self.old_output()
        self.assert_output_stays_with_child(path, path / "debug")

    def test_expired_output_with_an_open_file_stays(self) -> None:
        _source, path = self.old_output()
        self.assert_output_stays_with_child(path, path / "debug/output.d")

    def assert_output_stays_with_child(self, folder: Path, held: Path) -> None:
        staff_file = self.base / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        with (isolated_staff_file(staff_file, {}),
              subprocess.Popen([sys.executable, "-c", HOLD, str(held)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child):
            try:
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], 10)[0], "The child did not start.")
                self.assertEqual(child.stdout.readline(), "ready\n")
                if sys.platform == "linux":
                    (self.proc / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
                how = tmp_sweep.WORKS_IN if held.is_dir() else tmp_sweep.HOLDS_FILE
                uses = tmp_sweep.ProcessUsesKnown([(str(held), child.pid, how)])
                scan = (mock.patch.object(tmp_sweep, "lsof_paths", return_value=uses)
                        if sys.platform == "darwin" else nullcontext())
                with scan, redirect_stderr(errors := io.StringIO()):
                    self.assertNotIn(f"{folder} (sweep, expired build folder)", self.sweep())
                    self.assertEqual(len(errors.getvalue().splitlines()), 0)
            finally:
                _ = child.communicate(timeout=10)

    def test_expired_output_of_a_staff_home_stays(self) -> None:
        source, path = self.old_output()
        with isolated_staff_file(self.base / "staff.json", {}):
            showrunner = fixture_member("showrunner", name="proof")
            _ = fixture_member("unit", name="unit", parent=showrunner.id,
                               worktree=staff.PresentWorktree(local_machine(), source))
            self.assertNotIn(f"{path} (sweep, expired build folder)", self.sweep())

    def git_worktree(self, source: Path, *, ahead: bool) -> None:
        def git(*args: str) -> None:
            _ = subprocess.run(["git", "-C", str(source), "-c", "user.name=proof", "-c", "user.email=proof@invalid",
                                *args], check=True, capture_output=True, timeout=30)

        git("init", "-q")
        _ = (source / ".git/info/exclude").write_text("target\n")
        git("commit", "-q", "--allow-empty", "-m", "on main")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        if ahead:
            git("commit", "-q", "--allow-empty", "-m", "not on main")

    def test_expired_output_of_a_worktree_with_unmerged_work_is_listed_and_the_worktree_stays(self) -> None:
        # List 6356: unmerged commits and changed files keep the worktree. They do not keep its unused build output.
        source, path = self.old_output()
        self.git_worktree(source, ahead=True)
        changed = source / "changed.rs"
        _ = changed.write_text("not committed\n")
        commit = self.head_commit(source)
        for platform, printed in self.sweep_each_platform():
            with self.subTest(platform=platform):
                self.assertNotIn(f"{path} (sweep, expired build folder)", printed)
                if platform == "linux":
                    self.assertEqual(self.assessed, [(path, finished_output.IDLE_WORKTREE_OUTPUT_REASON)])
                else:
                    self.assertEqual(self.assessed, [])
                    self.assertIn(
                        f"kept {str(path)!r}: {checkout_safety.WorktreeKeepReason.AWAITING_MAIN.value}", printed)
                self.assertTrue(path.is_dir())
                self.assertEqual(self.head_commit(source), commit)
                self.assertEqual(changed.read_text(), "not committed\n")

    def test_expired_output_of_a_worktree_on_main_is_listed_with_its_own_reason(self) -> None:
        source, path = self.old_output()
        self.git_worktree(source, ahead=False)
        for platform, printed in self.sweep_each_platform():
            with self.subTest(platform=platform):
                if platform == "linux":
                    self.assertEqual(self.assessed, [(path, finished_output.IDLE_WORKTREE_OUTPUT_REASON)])
                    self.assertNotIn(f"{path} (sweep, expired build folder)", printed)
                else:
                    self.assertIn(f"{path} (sweep, expired build folder)", printed)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
    def test_an_unreadable_process_table_keeps_an_unused_output(self) -> None:
        source, path = self.old_output()
        self.git_worktree(source, ahead=False)

        def keep() -> str:
            return finished_output.unused_output_first_keep(path, self.build, time.time(), finished_output.building_programs())

        self.assertEqual(keep(), "")
        ended = self.proc / "17"
        ended.mkdir()
        self.assertEqual(keep(), "")
        (ended / "cmdline").mkdir()
        self.assertIn("cannot read the command of pid 17", keep())
        (ended / "cmdline").rmdir()
        builder = self.process(18, uid=os.geteuid(), cwd=self.base)
        _ = (builder / "cmdline").write_bytes(b"rustdoc\0")
        self.assertEqual(keep(), "")
        (builder / "cwd").unlink()
        (builder / "cwd").mkdir()
        self.assertIn("cannot read the work folder of rustdoc pid 18", keep())
        with mock.patch.object(tmp_sweep, "PROC_DIR", str(self.base / "absent")):
            self.assertIn("cannot read the process table", keep())

    def test_a_stop_ends_the_unused_outputs_and_keeps_the_rows(self) -> None:
        names = ("first", "second", "third", "fourth", "fifth")
        paths = tuple(self.build / "proof/unit" / name for name in names)
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        stop = sweep.SweepStop()
        judged: list[Path] = []

        def assess(path: Path, rows: removal_guard.RemovalList, _on_failure: object) -> None:
            judged.append(path)
            if len(judged) == 2:
                # The stop ends the walk of the second output.
                stop.requested = True
                return
            _ = rows.add_manual(removal_guard.Tool.BUILD, path, path, 0, "proof row")

        token = sweep.SWEEP_STOP.set(stop)
        try:
            with (mock.patch.object(removal_guard, "read"),
                  mock.patch.object(finished_output.UnusedOutputAssessment, "read",
                                    return_value=mock.Mock(assess=assess)),
                  redirect_stdout(io.StringIO()) as printed):
                status = sweep.sweep_idle_outputs(
                    finished_output.FinishedBuildFolders(idle_worktree_outputs=paths), plan, 0, sweep.SweepNotices(),
                    removing=False)
        finally:
            sweep.SWEEP_STOP.reset(token)
        self.assertEqual(status, 0)
        self.assertEqual(list(plan.rows), judged[:1])
        self.assertIn("the sweep stopped, 4 of 5 not assessed", printed.getvalue())

    def judged_in_turn(self, paths: Sequence[Path], stop_at: int = 0, *, stopped: bool = False) -> list[Path]:
        """Run the unused outputs of a full sweep, with a stop before them or in the walk of one. Give the outputs that it started."""
        stop = sweep.SweepStop()
        stop.requested = stopped
        judged: list[Path] = []

        def assess(path: Path, _rows: removal_guard.RemovalList, _on_failure: object) -> None:
            judged.append(path)
            stop.requested = len(judged) == stop_at

        token = sweep.SWEEP_STOP.set(stop)
        try:
            with (mock.patch.object(removal_guard, "read"),
                  mock.patch.object(finished_output.UnusedOutputAssessment, "read",
                                    return_value=mock.Mock(assess=assess)),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(sweep.sweep_idle_outputs(
                    finished_output.FinishedBuildFolders(idle_worktree_outputs=tuple(paths)),
                    removal_guard.RemovalList(removal_guard.Tool.BUILD), 0, sweep.SweepNotices(),
                    removing=False, keep_turn=True), 0)
        finally:
            sweep.SWEEP_STOP.reset(token)
        return judged

    def test_a_sweep_continues_with_the_unused_outputs_that_a_stopped_sweep_did_not_assess(self) -> None:
        """List 6305: a slow output cannot keep the outputs after it from their turn."""
        a, b, c, d = (self.build / "proof/unit" / name for name in "abcd")
        paths = (c, a, d, b)
        # A stop in the walk of a later output gives that output the next turn.
        self.assertEqual(self.judged_in_turn(paths, stop_at=3), [a, b, c])
        # A stop in the walk of the first output still gives the turn to the output after it.
        self.assertEqual(self.judged_in_turn(paths, stop_at=1), [c])
        self.assertEqual(self.judged_in_turn(paths), [d, a, b, c])

    def test_a_stop_before_the_first_unused_output_leaves_the_turn_record(self) -> None:
        paths = tuple(self.build / "proof/unit" / name for name in "abc")
        record = judged_outputs.turn_path()
        self.assertEqual(self.judged_in_turn(paths, stopped=True), [])
        self.assertFalse(record.exists())
        self.assertEqual(self.judged_in_turn(paths, stop_at=1), [paths[0]])
        saved = record.read_bytes()
        self.assertEqual(self.judged_in_turn(paths, stopped=True), [])
        self.assertEqual(record.read_bytes(), saved)

    def test_a_missing_or_bad_turn_record_starts_at_the_first_unused_output(self) -> None:
        paths = tuple(self.build / "proof/unit" / name for name in "abc")
        record = judged_outputs.turn_path()
        self.assertTrue(record.is_relative_to(self.base))
        self.assertFalse(record.exists())
        self.assertEqual(self.judged_in_turn(paths), list(paths))
        for text in (b"", b"\xff\0", b"{}"):
            with self.subTest(text):
                _ = record.write_bytes(text)
                self.assertEqual(self.judged_in_turn(paths), list(paths))
        with (mock.patch.object(judged_outputs, "write_bytes_atomic", side_effect=OSError("disk full")),
              redirect_stdout(io.StringIO()) as printed):
            sweep.save_last_unused_output(paths[0])
        self.assertEqual(printed.getvalue(), "unused outputs: cannot save the last assessed output: disk full\n")

    @unittest.skipUnless(sys.platform == "linux", "the Mac lists no unused output here")
    def test_only_a_full_sweep_that_is_no_dry_run_saves_the_turn(self) -> None:
        source, path = self.old_output()
        self.git_worktree(source, ahead=False)
        for dry_run, saved in ((True, None), (False, os.fsencode(path))):
            with (self.subTest(dry_run=dry_run), mock.patch.object(removal_guard, "read"),
                  mock.patch.object(finished_output, "assess_whole_folder", self.assess),
                  redirect_stdout(io.StringIO()) as printed):
                self.assertEqual(sweep.sweep_unused_folders(dry_run, now=time.time(), lint_settings=conf.read("lint")), 0)
                record = judged_outputs.turn_path()
                self.assertEqual(record.read_bytes() if record.exists() else None, saved, printed.getvalue())

    def retired_listing(self) -> tuple[sweep.RetiredBuildSweep, tuple[Path, ...]]:
        """Give a sweep of the retired unit, and its output in each of three repositories."""
        repositories = ("other", "proof", "third")
        for repository in repositories:
            (self.worktrees / repository / "unit").mkdir(parents=True)
        folders = tuple(output(self.build, "gone", repo=repository) for repository in repositories)
        host = conf.local_host_key_name()
        templates = f"{self.build}/<repo>/<unit>/<short> {self.build}/<repo>/<unit>"
        _ = write_config_fixture(conf.path("build_folders"), f"removal.path_templates.{host}={templates}\n")
        guard = removal_guard.read(build_top=self.build, mount_reader=lambda: (Path("/"), self.build),
                                   names=removal_guard.KnownNames(frozenset(repositories), frozenset({"unit"})))
        self.publish_empty_queue()
        _ = self.enterContext(mock.patch.object(sweep.RetiredBuildSweep, "guard", return_value=guard))
        return sweep.RetiredBuildSweep(self.build, frozenset({"unit"}), sweep.SweepNotices()), folders

    @unittest.skipUnless(sys.platform == "linux", "the Mac skips the retired unit rule")
    def test_the_listing_of_retired_outputs_reads_the_common_facts_one_time(self) -> None:
        """List 6305: each folder read the staff homes with 126 Git processes, and it scanned all processes."""
        retired, folders = self.retired_listing()
        runners = partial(finished_output.process_uses, proc=str(self.proc))
        with (mock.patch.object(staff_folders, "authority_published_folders",
                                wraps=staff_folders.authority_published_folders) as homes,
              mock.patch.object(tmp_sweep, "removal_process_paths", wraps=tmp_sweep.removal_process_paths) as processes,
              mock.patch.object(sweep, "process_uses", wraps=runners) as uses,
              redirect_stdout(io.StringIO()) as printed):
            retired.assess(finished_output.ALL_SWEEP_FOLDERS, removal_guard.ListMode.PRINT_ONLY, removing=False)
            self.assertEqual([path for path, step in retired.rows.items() if step is sweep.RetiredBuildStep.OUTPUT],
                             list(folders), printed.getvalue())
            self.assertEqual((homes.call_count, processes.call_count, uses.call_count), (1, 1, 1))
            for reader in (homes, processes, uses):
                retired.rows.clear()
                reader.side_effect = OSError("fixture fault")
                retired.assess(finished_output.ALL_SWEEP_FOLDERS, removal_guard.ListMode.PRINT_ONLY, removing=False)
                reader.side_effect = None
                self.assertEqual(retired.rows, {})
            # A fault with no text is not "no use".
            processes.side_effect = OSError()
            retired.assess(finished_output.ALL_SWEEP_FOLDERS, removal_guard.ListMode.PRINT_ONLY, removing=False)
            self.assertEqual(retired.rows, {})
        for folder in folders:
            self.assertEqual(printed.getvalue().count(f"kept {str(folder)!r}: fixture fault\n"), 3, printed.getvalue())
            self.assertEqual(printed.getvalue().count(f"kept {str(folder)!r}: OSError\n"), 1, printed.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "the Mac skips the retired unit rule")
    def test_a_retired_unit_folder_that_permits_no_search_keeps_only_its_own_outputs(self) -> None:
        retired, folders = self.retired_listing()
        closed = folders[1]
        self.addCleanup(closed.parent.chmod, 0o755)
        closed.parent.chmod(0o444)
        with (mock.patch.object(sweep, "process_uses", partial(finished_output.process_uses, proc=str(self.proc))),
              redirect_stdout(io.StringIO()) as printed):
            retired.assess(finished_output.ALL_SWEEP_FOLDERS, removal_guard.ListMode.PRINT_ONLY, removing=False)
        self.assertEqual([path for path, step in retired.rows.items() if step is sweep.RetiredBuildStep.OUTPUT],
                         [folders[0], folders[2]], printed.getvalue())
        self.assertEqual(printed.getvalue().count(f"kept {str(closed)!r}: [Errno 13]"), 1, printed.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "the Mac skips the retired unit rule")
    def test_a_use_that_starts_after_the_listing_keeps_a_retired_output(self) -> None:
        retired, folders = self.retired_listing()
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        folder = folders[0]
        with (mock.patch.object(sweep, "process_uses", partial(finished_output.process_uses, proc=str(self.proc))),
              redirect_stdout(io.StringIO()) as printed):
            retired.assess(finished_output.ALL_SWEEP_FOLDERS, plan, removing=False)
            self.assertIs(retired.rows[folder], sweep.RetiredBuildStep.OUTPUT, printed.getvalue())
            process = self.process(42, uid=os.geteuid(), cwd=folder)
            _ = retired.remove_one(folder, sweep.RetiredBuildStep.OUTPUT, retired.guard())
            shutil.rmtree(process)
            home = self.worktrees / folder.relative_to(self.build)
            with mock.patch.object(staff_folders, "authority_published_folders",
                                   side_effect=lambda: staff_folders.PublishedFolders(iter((home,)), iter(()))):
                _ = retired.remove_one(folder, sweep.RetiredBuildStep.OUTPUT, retired.guard())
        self.assertIn(f"kept {str(folder)!r}: pid 42 works in it {folder}\n", printed.getvalue())
        self.assertIn(f"kept {str(folder)!r}: {finished_output.STAFF_HOME_OUTPUT}\n", printed.getvalue())
        self.assertEqual((folder / "debug/output.d").read_text(), CANARY)

    def head_commit(self, source: Path) -> str:
        return subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True, timeout=30).stdout.strip()

    def sweep_each_platform(self) -> Iterator[tuple[str, str]]:
        """Give the printed text of one sweep for each platform. The Mac keeps the older Git checks."""
        for platform in ("linux", "darwin") if sys.platform == "linux" else ("darwin",):
            self.assessed = []
            system = mock.Mock(wraps=sys, platform=platform)
            with mock.patch.object(tmp_sweep, "sys", system), mock.patch.object(finished_output, "sys", system):
                printed = self.sweep()
            yield platform, printed

    def test_expired_output_without_a_process_or_staff_home_is_listed(self) -> None:
        _source, path = self.old_output()
        platforms = ("linux", "darwin") if sys.platform == "linux" else ("darwin",)
        for platform in platforms:
            system = mock.Mock(wraps=sys, platform=platform)
            with (self.subTest(platform=platform), mock.patch.object(tmp_sweep, "sys", system),
                  mock.patch.object(finished_output, "sys", system)):
                self.assertIn(f"{path} (sweep, expired build folder)", self.sweep())

    def test_repository_sweep_lists_only_output_of_the_selected_repository(self) -> None:
        checkout = self.base / "proof"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "git@example.invalid:group/proof.git"], check=True, timeout=30)
        _ = write_config_fixture(conf.path("build_folders"), f"main_checkout.proof={checkout}\n")
        source, selected = self.old_output()
        other_source, other = self.old_output(repo="other")
        listed = self.sweep()
        self.assertIn(f"{selected} (sweep, expired build folder)", listed)
        self.assertIn(f"{other} (sweep, expired build folder)", listed)

        fixed = self.build / "proof/mac"
        other_fixed = self.build / "other/mac"
        fixed.mkdir()
        other_fixed.mkdir()
        with (redirect_stdout(io.StringIO()) as printed,
              mock.patch.object(sweep, "sweep_leftover_parts", wraps=sweep.sweep_leftover_parts) as parts):
            status = sweep.main(["--unused-folders", "--dry-run", "--repo", str(checkout)])
        self.assertEqual(status, 0, printed.getvalue())
        self.assertIn(f"{selected} (sweep, expired build folder)", printed.getvalue())
        self.assertNotIn(str(other), printed.getvalue())
        assert parts.call_args is not None
        selected_outputs = cast(tuple[Path, ...], parts.call_args.args[0])
        self.assertIn(fixed, selected_outputs)
        self.assertNotIn(other_fixed, selected_outputs)
        for path in (source, selected, other_source, other):
            self.assertTrue(path.is_dir(), path)

    def test_unreadable_staff_record_keeps_all_expired_outputs(self) -> None:
        _ = self.old_output()
        _ = self.old_output("another")
        staff_file = self.base / "staff.json"
        _ = staff_file.write_text("{")
        with isolated_staff_file(staff_file, {}), redirect_stderr(errors := io.StringIO()):
            self.assertNotIn("expired build folder", self.sweep())
        line, = errors.getvalue().splitlines()
        self.assertIn(f"kept, not listed: {self.build}", line)
        self.assertIn("cannot read staff record", line)

    def test_expiry_scans_build_output_and_numbered_copies_once(self) -> None:
        _, path = self.old_output()
        copy = output(self.build, "1")
        scan = tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(FIRST_FIXTURE_PID,))
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(tmp_sweep, "removal_process_paths", return_value=scan) as read):
            self.assertEqual(finished_output.unprotected_output_folders(
                (path, copy), self.build, ignore_unreadable=True), (path, copy))
        read.assert_called_once()

    def test_unavailable_process_table_keeps_build_output(self) -> None:
        _, path = self.old_output()
        _ = output(self.build, "gone")
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(tmp_sweep, "removal_process_paths", return_value=tmp_sweep.ProcessUsesIncomplete()),
              redirect_stderr(errors := io.StringIO())):
            self.assertNotIn(f"{path} (sweep, expired build folder)", self.sweep())
        self.assertEqual(self.assessed, [])
        self.assertIn("process use scan is incomplete", errors.getvalue())

    def test_partial_lsof_keeps_the_expiry_batch(self) -> None:
        _ = self.old_output()
        _ = self.old_output("another")
        row = f"p{FIRST_FIXTURE_PID}\nfcwd\nn/elsewhere"
        for status, stdout, stderr, reason in (
            (1, row + "\n", "", "lsof exited 1"),
            (0, row + "\n", "a warning\nmore detail\n", "lsof reported a warning"),
            (0, row, "", "lsof output is incomplete"),
        ):
            with self.subTest(reason=reason):
                result = subprocess.CompletedProcess(tmp_sweep.LSOF, status, stdout, stderr)
                with (mock.patch.object(sys, "platform", "darwin"),
                      mock.patch.object(subprocess, "run", return_value=result),
                      redirect_stderr(errors := io.StringIO())):
                    self.assertEqual(finished_output.unprotected_output_folders(
                        (self.build / "proof/unit/work", self.build / "proof/unit/another"), self.build), ())
                line, = errors.getvalue().splitlines()
                self.assertIn(reason, line)

    def test_expired_output_of_a_staff_home_with_a_host_alias_stays(self) -> None:
        source, path = self.old_output()
        mac = next(machine for machine in machines.workstations() if machine.platform == "darwin")
        hostname = next(name for name in mac.host_names if name.casefold() != mac.alias.casefold())
        with (mock.patch("scripts.agents.remote.local_machine", return_value=hostname),
              mock.patch.object(tmp_sweep, "removal_process_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
            self.register_home(source, mac.alias)
            self.assertNotIn(f"{path} (sweep, expired build folder)", self.sweep())

    def register_home(self, source: Path, machine: str) -> None:
        showrunner = fixture_member("showrunner", name="proof")
        _ = fixture_member("unit", name="unit", parent=showrunner.id,
                           worktree=staff.PresentWorktree(machine, source))

    def test_finished_output_linked_from_a_staff_home_stays(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        path = output(self.build, "gone")
        home = self.base / "home"
        home.mkdir()
        (home / "target").symlink_to(path)
        self.register_home(home, local_machine())
        _ = self.sweep()
        self.assertEqual(self.assessed, [])

    def use_legacy_assignment(self, home: Path, path: Path) -> None:
        record = record_legacy_worktree(self.base, home, path)
        self.assertEqual(record.path, str(home))
        self.register_home(home, local_machine())

    def test_legacy_home_without_target_keeps_recorded_output(self) -> None:
        source, path = self.old_output()
        (source / "target").unlink()
        source.rmdir()
        home = self.base / "legacy-home"
        self.use_legacy_assignment(home, path)
        self.assertFalse((home / "target").exists())
        self.assertNotIn(str(path), self.sweep())
        self.assertEqual(self.assessed, [])

    def test_missing_git_directory_refuses_removal_for_a_nested_staff_home(self) -> None:
        source, recorded = self.old_output("recorded")
        (source / "target").unlink()
        checkout = self.base / "legacy-home"
        _ = record_legacy_worktree(self.base, checkout, recorded)
        launch = checkout / "nested"
        launch.mkdir()
        self.register_home(launch, local_machine())
        self.move_git_directory(checkout)
        _, unrelated = self.old_output("unrelated")
        for path in (recorded, unrelated):
            self.assertIn("is missing", finished_output.staff_home_output_use(path, self.build))
        with redirect_stderr(errors := io.StringIO()):
            self.assertNotIn("expired build folder", self.sweep())
        self.assertIn(f"{checkout / '.git'}:", errors.getvalue())

    def move_git_directory(self, checkout: Path) -> None:
        directory = git_files.at(checkout).git_dir
        _ = directory.rename(self.base / "saved-git-directory")

    def test_stale_assignment_keeps_output(self) -> None:
        source, path = self.old_output()
        (source / "target").unlink()
        source.rmdir()
        home = self.base / "legacy-home"
        self.use_legacy_assignment(home, path)
        self.assertEqual(home.rename(self.base / "unregistered-location"), self.base / "unregistered-location")
        home.mkdir()
        with redirect_stderr(errors := io.StringIO()):
            self.assertNotIn(str(path), self.sweep())
        self.assertIn("kept, not listed", errors.getvalue())
        self.assertEqual(self.assessed, [])

    def test_wrong_repo_assignment_keeps_both_outputs(self) -> None:
        paths: list[Path] = []
        for repo in ("proof", "other"):
            source, path = self.old_output(repo=repo)
            (source / "target").unlink()
            source.rmdir()
            paths.append(path)
        self.use_legacy_assignment(self.base / "legacy-home", paths[1])
        report = self.sweep()
        for path in paths:
            self.assertNotIn(str(path), report)
        self.assertEqual(self.assessed, [])

    def checkout_with_different_origin(self) -> tuple[Path, Path, Path]:
        recorded_source, recorded = self.old_output()
        expected_source, expected = self.old_output(repo="other")
        for source in (expected_source, recorded_source):
            (source / "target").unlink()
            source.rmdir()
        checkout = self.base / "legacy-home"
        record = record_legacy_worktree(self.base, checkout, recorded)
        sibling = self.base / "sibling"
        _ = (self.base / "legacy-origin.gitconfig").write_text(
            '[url "https://example.invalid/other.git"]\n\tinsteadOf = https://example.invalid/proof.git\n',
            encoding="utf-8",
        )
        environment = fixture_git_environment(self.base)
        for arguments in (
            ("worktree", "add", "-b", "sibling", str(sibling), record.base),
            ("config", "includeIf.onbranch:legacy.path", str(self.base / "legacy-origin.gitconfig")),
        ):
            _ = subprocess.run(["git", "-C", record.repo, *arguments], check=True,
                               capture_output=True, timeout=30, env=environment)
        self.assertEqual(git_files.at(checkout).common_dir, git_files.at(sibling).common_dir)
        self.assertEqual(build_folders.repo_word(sibling), "proof")
        self.assertEqual(build_folders.repo_word(checkout), "other")
        return checkout, recorded, expected

    def test_missing_git_directory_refuses_removal_with_different_checkout_origins(self) -> None:
        checkout, recorded, expected = self.checkout_with_different_origin()
        self.register_home(checkout, local_machine())
        for path in (expected, recorded):
            self.assertEqual(finished_output.staff_home_output_use(path, self.build),
                             finished_output.STAFF_HOME_OUTPUT)

        self.move_git_directory(checkout)
        for path in (expected, recorded):
            reason = finished_output.staff_home_output_use(path, self.build)
            self.assertIn(f"{checkout / '.git'}:", reason)
            self.assertIn("is missing", reason)
        self.assertEqual(finished_output.recorded_output_names(checkout), (recorded,))
        with redirect_stderr(errors := io.StringIO()):
            self.assertNotIn("expired build folder", self.sweep())
        self.assertIn(f"{checkout / '.git'}:", errors.getvalue())

    def test_missing_git_directory_refuses_adoption_after_final_output_check(self) -> None:
        checkout, recorded, expected = self.checkout_with_different_origin()

        def lose_git_directory() -> None:
            self.move_git_directory(checkout)
            self.assertEqual(finished_output.recorded_output_names(checkout), (recorded,))

        self.assert_adoption_refused_after_final_output_check(checkout, expected, lose_git_directory)

    def test_missing_git_directory_refuses_main_checkout_adoption_after_final_output_check(self) -> None:
        checkout = self.base / "proof-main"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "https://example.invalid/proof.git"], check=True, timeout=30)
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"), f"main_checkout.proof.{host}={checkout}\n")
        expected = self.build / "proof/main"
        (expected / "debug").mkdir(parents=True)
        _ = (expected / "debug/output.d").write_text(CANARY)
        with build_folders.folder_removal_lease(expected, create=True):
            pass
        launch = checkout / "nested"
        launch.mkdir()
        self.assertEqual(finished_output.recorded_output_names(launch), (expected,))

        def lose_git_directory() -> None:
            self.move_git_directory(checkout)
            _ = (checkout / ".git").write_text("gitdir: ../missing-main-git\n")
            self.assertEqual(finished_output.recorded_output_names(launch), ())

        self.assert_adoption_refused_after_final_output_check(launch, expected, lose_git_directory)

    def assert_adoption_refused_after_final_output_check(self, checkout: Path, expected: Path,
                                                        lose_git_directory: Callable[[], None]) -> None:
        row = fixture_member("producer", name="adopter")
        location = staff.PresentWorktree(local_machine(), checkout)
        host = conf.local_host_key_name()
        templates = f"{self.build}/<repo>/<unit>/<short> {self.build}/<repo>/main"
        _ = write_config_fixture(conf.path("build_folders"), f"removal.path_templates.{host}={templates}\n")
        names = removal_guard.KnownNames(frozenset({"other", "proof"}), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names,
                                   mount_reader=lambda: (Path("/"), self.build))
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        _ = finished_output.check_whole_folder(guard, expected, plan, "idle build folder",
                                               check_use=lambda path, guard: "")

        def adopt() -> staff.StaffRow:
            return staff.set_worktree(row.id, location, expected=row.worktree)

        with (ThreadPoolExecutor(1) as tasks,
              mock.patch.object(folder_publication, "probe_timing", return_value=build_folder_lock.NO_WAIT)):
            def after_staff_check(_path: Path, _guard: removal_guard.RemovalGuard) -> str:
                lose_git_directory()
                with self.assertRaisesRegex(staff.StaffRefused, "is missing"):
                    _ = tasks.submit(adopt).result(timeout=5)
                return "keep the output for inspection"

            result = finished_output.remove_listed_output(plan.rows[expected], guard, check_use=after_staff_check)
        self.assertEqual(result, removal_guard.Kept("keep the output for inspection"))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual((expected / "debug/output.d").read_text(), CANARY)

    def test_output_adopted_after_listing_stays(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        names = removal_guard.KnownNames(frozenset({"proof"}), frozenset({"unit"}))

        def idle(_path: Path, _guard: removal_guard.RemovalGuard) -> str:
            return ""

        for name, reason in (("gone", finished_output.FINISHED_REASON), ("idle", "idle build folder"),
                             ("retirement", finished_output.FINISHED_REASON), ("both", finished_output.FINISHED_REASON)):
            with self.subTest(name=name, reason=reason):
                path = output(self.build, name)
                guard = removal_guard.read(build_top=self.build, names=names,
                                           mount_reader=lambda: (Path("/"), self.build))
                plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
                home = self.base / name
                home.mkdir()
                staff_file = home / "staff.json"
                _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
                deleted: list[str] = []
                with isolated_staff_file(staff_file, {}):
                    _ = finished_output.check_whole_folder(guard, path, plan, reason, check_use=idle)
                    (home / "target").symlink_to(path)
                    if name != "retirement":
                        self.register_home(home, local_machine())
                    if name in ("retirement", "both"):
                        claim = staff.RetirementCheckoutClaim("a" * 32, local_machine(), home, home)
                        record = replace(staff.authority_snapshot(), retirement_cleanup={staff.StaffId(str(uuid4())): claim})
                        _ = staff_file.write_text(record.encode())
                    result = finished_output.remove_listed_output(
                        plan.rows[path], guard, check_use=idle, record_delete=deleted.append,
                    )
                expected = "an open retirement holds this output" if name == "retirement" else finished_output.STAFF_HOME_OUTPUT
                self.assertEqual(result, removal_guard.Kept(expected))
                self.assertEqual((path / "debug" / "output.d").read_text(), CANARY)
                self.assertEqual(deleted, [])

    def verify_output(self) -> Path:
        """Make an old, marked Verify output. Its owner ended."""
        checkout = self.base / "checkout"
        checkout.mkdir()
        self.build.mkdir(parents=True, exist_ok=True)
        path = verify_target.allocate_output(checkout, self.build, FIRST_FIXTURE_PID)
        for used in (path / build_folders.COPY_USE_STAMP, path):
            os.utime(used, (OLD, OLD))
        return path

    def assess_verify_output(self, form: removal_guard.Form, before_check: Callable[[], None] = lambda: None,
                             ) -> tuple[removal_guard.RemovalGuard, removal_guard.RemovalList,
                                        finished_output.FinishedBuildFolders]:
        """Assess the build root. The call runs after the age selection and before the folder lock."""
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build.joinpath(*form.value)}\n")
        names = removal_guard.KnownNames(frozenset({"proof"}), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)

        def read_guard() -> removal_guard.RemovalGuard:
            before_check()
            return guard

        with (mock.patch.object(removal_guard, "read", side_effect=read_guard),
              mock.patch.object(finished_output, "form_folder_use", return_value=""),
              redirect_stdout(io.StringIO())):
            cutoff = time.time() - 86400
            notices = sweep.SweepNotices()
            found = finished_output.finished_build_folders(self.build, plan, cutoff)
            self.assertEqual(sweep.sweep_idle_outputs(found, plan, cutoff, notices, removing=False), 0)
        self.assertEqual(notices.failures, {}, "a kept Verify output sends no failure notice")
        return guard, plan, found

    def test_a_verify_output_stays_at_assessment_while_its_owner_is_not_ended(self) -> None:
        path = self.verify_output()
        lease = build_folders.lease_path(path)
        ended = lease.read_text()
        for text, listed in ((ended, True), (json.dumps({"pid": os.getpid()}), False), ("{", False), ("{}", False)):
            with self.subTest(text=text):
                _ = lease.write_text(text)
                _, plan, _ = self.assess_verify_output(removal_guard.Form.VERIFY)
                self.assertEqual(list(plan.rows), [path] if listed else [])
        lease.unlink()
        _, plan, _ = self.assess_verify_output(removal_guard.Form.VERIFY)
        self.assertEqual(list(plan.rows), [path], "without a lease file there is no owner to check")
        _ = lease.write_text(ended)
        path.with_name(path.name + ".lock").unlink()
        _, plan, _ = self.assess_verify_output(removal_guard.Form.VERIFY)
        self.assertEqual(list(plan.rows), [], "a lease without its lock proves no ended owner")

    def test_a_verify_output_stays_at_removal_while_its_owner_is_not_ended(self) -> None:
        path = self.verify_output()
        lease = build_folders.lease_path(path)
        ended = lease.read_text()
        guard, plan, _ = self.assess_verify_output(removal_guard.Form.VERIFY)
        rule = sweep.IDLE_WORKTREE_OUTPUT_RULE
        proved = ProvedRule(rule.rule, rule.record, rule.reasons)
        with (mock.patch.object(sweep, "IDLE_WORKTREE_OUTPUT_RULE", proved),
              mock.patch.object(sweep, "form_folder_use", return_value=""),
              mock.patch.object(sweep, "record_target_deletes"),
              mock.patch.object(finished_output, "record_sweep_removal", return_value=True)):
            for text in (json.dumps({"pid": os.getpid()}), "{"):
                with self.subTest(text=text):
                    _ = lease.write_text(text)
                    self.assertIsInstance(sweep.remove_listed_output(plan.rows[path], guard), removal_guard.Kept)
                    self.assertTrue(path.is_dir())
            _ = lease.write_text(ended)
            self.assertEqual(sweep.remove_listed_output(plan.rows[path], guard), removal_guard.Removed())
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_a_verify_output_stays_when_its_mark_goes_away_after_the_age_selection(self) -> None:
        path = self.verify_output()

        def lose_mark() -> None:
            (path / build_folders.COPY_USE_STAMP).unlink()
            os.utime(path, (OLD, OLD))

        _, plan, found = self.assess_verify_output(removal_guard.Form.VERIFY, lose_mark)
        self.assertEqual(found.idle_worktree_outputs, (path,), "the age selection must take the folder")
        self.assertEqual(plan.rows, {})
        self.assertTrue(path.is_dir())

    def test_a_verify_output_stays_when_it_is_used_after_the_age_selection(self) -> None:
        path = self.verify_output()
        _, plan, found = self.assess_verify_output(
            removal_guard.Form.VERIFY, lambda: os.utime(path / build_folders.COPY_USE_STAMP))
        self.assertEqual(found.idle_worktree_outputs, (path,), "the age selection must take the folder")
        self.assertEqual(plan.rows, {})
        self.assertTrue(path.is_dir())

    def test_a_verify_output_gets_only_a_manual_row_without_its_config_entry_or_an_approved_repository(self) -> None:
        path = self.verify_output()
        unapproved = self.build / "unapproved" / path.relative_to(self.build / path.parts[-3])
        for name, folder, form in (("config entry", path, removal_guard.Form.SHORT),
                                   ("repository", unapproved, removal_guard.Form.VERIFY)):
            with self.subTest(name=name):
                if folder != path:
                    _ = path.parents[1].rename(folder.parents[1])
                _, plan, found = self.assess_verify_output(form)
                self.assertEqual(found.kept_outputs, (), "no parts rule applies to a Verify output")
                self.assertEqual(list(plan.rows), [folder])
                row = plan.rows[folder]
                # A row with no fingerprint is for review only.
                self.assertEqual((row.reason, row.fingerprint), ("expired build folder", ""))
                self.assertTrue(folder.is_dir())

    def test_the_unused_output_rule_needs_no_worktree_for_an_exact_verify_output(self) -> None:
        refused = build_folders.NoUnusedOutputForm.REFUSED
        # The completion of a stopped removal asks for the unit folder with an empty short name.
        for unit, name, expected in (
                (".verify", f"w-{'0' * 64}", ()), (".verify", "", ()), (".verify", f"w-{'0' * 63}", refused),
                (".verify", "short", refused), (".hidden", "", refused), (".hidden", f"w-{'0' * 64}", refused),
                ("unit", "short", (Path("proof/unit/short"),))):
            with self.subTest(unit=unit, name=name):
                form = build_folders.WorktreeOutput("proof", unit, name)
                self.assertEqual(build_folders.unused_output_worktrees(form), expected)

    def test_the_folder_form_must_fit_the_reason_of_the_row(self) -> None:
        host = conf.local_host_key_name()
        templates = " ".join(str(self.build.joinpath(*form.value)) for form in (
            removal_guard.Form.SHORT, removal_guard.Form.MAIN, removal_guard.Form.VERIFY))
        _ = write_config_fixture(conf.path("build_folders"), f"removal.path_templates.{host}={templates}\n")
        names = removal_guard.KnownNames(frozenset({"proof"}), frozenset({"unit"}))
        short = self.build / "proof/unit/short"
        main = self.build / "proof/main"
        verify = self.build / "proof/.verify" / f"w-{'0' * 64}"
        for path in (short, main, verify):
            path.mkdir(parents=True)
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        unfit = removal_guard.Kept("the folder form does not fit the reason of the row")
        reached = removal_guard.Kept("the row reached the removal")
        idle = finished_output.IDLE_WORKTREE_OUTPUT_REASON
        berth = finished_output.IDLE_BERTH_REASON
        idle_rule, berth_rule = (ProvedRule(rule.rule, rule.record, rule.reasons) for rule in (
            sweep.IDLE_WORKTREE_OUTPUT_RULE, sweep.CARGO_BERTH_OUTPUT_RULE))
        with (mock.patch.object(sweep, "IDLE_WORKTREE_OUTPUT_RULE", idle_rule),
              mock.patch.object(sweep, "CARGO_BERTH_OUTPUT_RULE", berth_rule),
              mock.patch.object(finished_output, "remove_listed_output", return_value=reached)):
            for path, reason, expected in (
                    (verify, idle, reached), (short, idle, reached), (main, idle, unfit),
                    (verify, berth, unfit), (short, berth, reached), (main, berth, unfit),
                    (verify, finished_output.FINISHED_REASON, unfit), (verify, sweep.IDLE_REASON, unfit),
                    (verify, target_leftovers.Kind.OLD_UNIT.value, unfit),
                    (short, aws_package_sweep.REASON, removal_guard.Kept("only the full AWS package sweep can remove this folder")),
                    (short, base_sweep.REASON, removal_guard.Kept("only the full base sweep can remove this folder")),
                    (short, picture_sweep.REASON, removal_guard.Kept("only the full picture sweep can remove this folder")),
                    (short, finished_output.FINISHED_REASON, reached), (main, sweep.IDLE_REASON, reached)):
                with self.subTest(path=path, reason=reason):
                    row = removal_guard.ListedEntry(removal_guard.Tool.BUILD, path, path, 0,
                                                    removal_guard.UnknownMaker.NO_EVIDENCE, reason, "", 0)
                    self.assertEqual(sweep.remove_listed_output(row, guard), expected)
                    if reason in (picture_sweep.REASON, base_sweep.REASON, aws_package_sweep.REASON):
                        with mock.patch.object(sys, "platform", "darwin"):
                            self.assertEqual(sweep.remove_listed_output(row, guard), expected)

    def test_only_output_of_a_removed_worktree_is_assessed(self) -> None:
        (self.worktrees / "proof" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone")
        for name, unit, repo in (("present", "unit", "proof"), ("hidden", ".hidden", "proof"),
                                 ("other", "unit", "test-runs"), ("7", "unit", "proof")):
            _ = output(self.build, name, repo=repo, unit=unit)
        (self.build / "proof" / "unit" / "link").symlink_to(gone)
        _ = self.sweep()
        self.assertEqual(self.assessed, [(gone, finished_output.FINISHED_REASON)])

    def test_finished_claude_output_is_listed_while_live_output_stays(self) -> None:
        (self.worktrees / "claude" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone", repo="claude")
        present = output(self.build, "present", repo="claude")
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        names = removal_guard.KnownNames(frozenset({"claude"}), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with (mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(finished_output, "form_folder_use", return_value=""),
              redirect_stdout(io.StringIO())):
            result = finished_output.finished_build_folders(self.build, plan, time.time() - 86400)
        self.assertEqual(result.worktree_outputs, (gone,))
        self.assertEqual(list(plan.rows), [gone])
        self.assertEqual(plan.rows[gone].reason, finished_output.FINISHED_REASON)
        for folder in (gone, present):
            self.assertEqual((folder / "debug" / "output.d").read_text(), CANARY)

    def test_finished_outputs_share_one_process_scan(self) -> None:
        self.publish_empty_queue()
        (self.worktrees / "proof").mkdir(parents=True)
        idle = output(self.build, "idle")
        busy_file = output(self.build, "busy-file")
        waiting = output(self.build, "waiting")
        busy_cwd = output(self.build, "busy-cwd")
        cwd_pid = FIRST_FIXTURE_PID + 1
        file_pid = FIRST_FIXTURE_PID + 2
        waiting_pid = FIRST_FIXTURE_PID + 3
        process = self.proc / str(cwd_pid)
        (process / "fd").mkdir(parents=True)
        (process / "cwd").symlink_to(busy_cwd)
        (process / "exe").symlink_to(sys.executable)
        (process / "root").symlink_to("/")
        _ = (process / "status").write_text(
            f"State:\tS\nUid:\t{os.geteuid()}\t{os.geteuid()}\nThreads:\t1\n",
        )
        _ = (process / "cmdline").write_text(f"cargo-nextest\0nextest\0run\0--target-dir\0{waiting}\0")
        _ = (process / "maps").write_text(f"1000-2000 r--p 00000000 00:00 1 {busy_file}/debug/output.d\n")
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        names = removal_guard.KnownNames(frozenset({"proof"}), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        lsof = tuple(arg for arg in tmp_sweep.LSOF if arg != "-w")
        reads = (
            subprocess.CompletedProcess(
                lsof, 0, f"p{cwd_pid}\nfcwd\nn{busy_cwd}\np{file_pid}\nf3\nn{busy_file}/debug/output.d\n", "",
            ),
            subprocess.CompletedProcess(
                finished_output.MAC_BUILD_PS, 0,
                f"{waiting_pid} {FIRST_FIXTURE_PID} cargo nextest run --target-dir={waiting}\n", "",
            ),
        )
        platforms = ("linux", "darwin") if sys.platform == "linux" else ("darwin",)
        for platform in platforms:
            with (self.subTest(platform=platform), ExitStack() as fixtures,
                  mock.patch.object(removal_guard, "read", return_value=guard),
                  mock.patch.object(finished_output, "whole_folder_build_held", return_value=False),
                  mock.patch.object(tmp_sweep, "process_uses_with_lsof", side_effect=AssertionError("second scan")),
                  mock.patch.object(finished_output, "process_uses", side_effect=AssertionError("second scan")),
                  mock.patch.object(tmp_sweep, "removal_process_paths", wraps=tmp_sweep.removal_process_paths) as scan,
                  redirect_stdout(io.StringIO())):
                run = None
                if platform == "darwin":
                    mac = mock.Mock(wraps=sys, platform=platform)
                    _ = fixtures.enter_context(mock.patch.object(tmp_sweep, "sys", mac))
                    _ = fixtures.enter_context(mock.patch.object(finished_output, "sys", mac))
                    _ = fixtures.enter_context(mock.patch.object(
                        floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset()),
                    ))
                    run = fixtures.enter_context(mock.patch.object(subprocess, "run", side_effect=reads))
                plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
                _ = finished_output.finished_build_folders(self.build, plan, time.time() - 86400)
                scan.assert_called_once()
                self.assertEqual(list(plan.rows), [idle])
                if run is not None:
                    self.assertEqual(run.call_args_list, [
                        mock.call(lsof, capture_output=True, text=True, errors="replace",
                                  timeout=tmp_sweep.LSOF_TIMEOUT_SECONDS, check=False),
                        mock.call(finished_output.MAC_BUILD_PS, capture_output=True, text=True, check=True,
                                  timeout=finished_output.MAC_BUILD_PS_TIMEOUT),
                    ])

    def test_a_repository_without_a_worktree_folder_assesses_nothing(self) -> None:
        _ = output(self.build, "gone")
        _ = self.sweep()
        self.assertEqual(self.assessed, [])

    def test_a_refused_guard_keeps_every_finished_folder(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        for name in ("one", "two"):
            _ = output(self.build, name)
        printed = self.sweep(removal_guard.Refused(removal_guard.RefusalReason.UNAVAILABLE_STAFF))
        self.assertIn("kept 2 finished build folders: ", printed)
        self.assertEqual(self.assessed, [])


GIT_ENVIRONMENT = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
FINISHED = ("landed",)
# synced is a worktree with no commit that a fast-forward put on main.
KEPT = ("home", "fresh", "synced", "changed", "ahead")


def write_worktree_proof(record: Path) -> None:
    record.parent.mkdir(parents=True, exist_ok=True)
    names = [f"sweep-{index:032x}.jsonl" for index in range(3)]
    _ = record.write_text(json.dumps({"removal_lists": names}))


def write_worktree_record(state: Path, path: Path, repo: Path, output: Path) -> Path:
    """Write the record that worktrees.py make saves for a worktree. Its branch has the name of its folder."""
    record = state / "made" / (hashlib.sha256(str(path).encode()).hexdigest() + ".json")
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_text(json.dumps({
        "version": 1, "path": str(path), "branch": path.name, "repo": str(repo), "base": "", "merge_branch": "main",
        "owner": "unit", "made_at": "2026-12-01T00:00:00+00:00", "unit": "unit", "short_name": path.name,
        "output": str(output), "stage": "done"}))
    return record


class FinishedWorktreeTests(unittest.TestCase):
    source: Path = Path()
    workspace: Path = Path()
    config: Path = Path()
    base: Path = Path()

    @override
    def setUp(self) -> None:
        _ = self.enterContext(mock.patch.object(sweep, "mac_sweep_proved", return_value=True))
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_fault", return_value=""))
        _ = self.enterContext(proved_build_output())
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktrees-"))).resolve()
        self.workspace = self.base / "worktrees"
        self.source = self.base / "source"
        environment = config_environment(self.base / "config")
        self.config = Path(environment["CONF_DIR"]) / "build_folders.conf"
        staff = self.base / "staff.json"
        showrunner, unit = "33333333-3333-4333-8333-333333333333", "22222222-2222-4222-8222-222222222222"
        units = self.workspace / "proof/unit"
        _ = staff.write_text(json.dumps({"schema": 2, "rows": [
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "proof"},
            {"id": unit, "parent": showrunner, "kind": "unit", "name": "unit", "unit_type": "direct",
             "worktree": {"machine": local_machine(), "path": str(units / "home"), "state": "present"}},
        ]}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment, **GIT_ENVIRONMENT, "HOME": str(self.base), "STAFF_FILE": str(staff),
            "LINT_SWEEP_STATE_DIR": str(self.base / "sweep"),
            "BUILDLOG_DIR": str(self.base / "buildlog"),
            "BUILD_HOLD_DIR": str(self.base / "holders"),
        })))
        tools = self.base / "unconfigured"
        tools.mkdir()
        write_unconfigured_berth(tools)
        os.environ["PATH"] = str(tools) + os.pathsep + os.environ["PATH"]
        for rule in sweep.FINISHED_WORKTREE_RULES.values():
            write_worktree_proof(rule.path())
        origin = self.base / "proof.git"
        self.git(self.base, "init", "-q", "--bare", "--initial-branch=main", str(origin))
        self.git(self.base, "clone", "-q", str(origin), str(self.source))
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", "Create the fixture")
        self.git(self.source, "push", "-q", "origin", "main")
        for name in (*FINISHED, *KEPT):
            branch = ("-b", name) if name in ("landed", "synced") else ("--detach",)
            self.git(self.source, "worktree", "add", "-q", *branch, str(units / name), "origin/main")
            if "-b" in branch:
                _ = write_worktree_record(self.base / ".local/state/worktrees", units / name, self.source,
                                          build_folders.build_root() / "proof/unit" / name)
        self.git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
        self.git(units / "landed", "push", "-q", "origin", "HEAD:main")
        self.git(units / "synced", "fetch", "-q", "origin")
        self.git(units / "synced", "merge", "-q", "--ff-only", "origin/main")
        _ = (units / "changed/new.txt").write_text(CANARY)
        self.git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Keep a local commit")

    def git(self, path: Path, *arguments: str) -> None:
        result = subprocess.run(["git", "-C", str(path), *arguments], capture_output=True, text=True, timeout=30,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    @contextmanager
    def fixed_machine(self, mode: str) -> Generator[None]:
        """Give the sweep code the settings of the fixture and a fixed process scan."""
        settings = (f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n",
                    f"removal.mode={mode}\n")
        _ = write_config_fixture(self.config, "".join(settings))
        # On a busy machine a thread in exit can make the live scan unreadable.
        scan = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.base),))
        with (mock.patch.object(checkout_safety, "linux_process_directories", return_value=scan),
              mock.patch.object(checkout_safety, "mac_process_directories", return_value=scan),
              private_mac_process_reads()):
            yield

    def sweep(self, mode: str, *, status: int = 0, dry_run: bool = False) -> str:
        text = io.StringIO()
        with self.fixed_machine(mode), redirect_stdout(text):
            result = sweep.sweep_unused_folders(dry_run, now=time.time(), lint_settings=conf.read("lint"))
        self.assertEqual(result, status, text.getvalue())
        return text.getvalue()

    def assert_notice(self, send: mock.Mock, path: Path, count: int, printed: str) -> str:
        """Check the number of the sent notices and give the reason of the path in the last one."""
        self.assertEqual(send.call_count, count, printed)
        rows = cast(tuple[tuple[Path, str], ...], send.call_args.args[0]) if send.call_args is not None else ()
        reasons = [reason for told, reason in rows if told == path]
        self.assertEqual(len(reasons), min(count, 1), rows)
        return "".join(reasons)

    def parts(self) -> tuple[bool, bool, bool, bool]:
        """Tell which parts of the landed worktree exist: checkout, build folder, local branch, branch on origin."""
        def branch(repo: Path) -> bool:
            return not subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "-q", "refs/heads/landed"],
                                      check=False, timeout=30).returncode

        return ((self.workspace / "proof/unit/landed").exists(), self.output.exists(), branch(self.source),
                branch(self.base / "proof.git"))

    @property
    def output(self) -> Path:
        return build_folders.build_root() / "proof/unit/landed"

    def push_landed(self, *, built: bool = False) -> Path:
        """Give the landed worktree a branch on origin. Only the sandbox proof can remove a build folder."""
        landed = self.workspace / "proof/unit/landed"
        if built:
            _ = output(build_folders.build_root(), "landed")
        self.git(landed, "push", "-q", "origin", "landed")
        self.assertEqual(self.parts(), (True, built, True, True))
        return landed

    def test_each_worktree_that_gets_no_check_has_a_line(self) -> None:
        """List 6305: the sweep kept these worktrees and printed nothing."""
        units = self.workspace / "proof/unit"
        records = self.base / ".local/state/worktrees"
        output_folder = build_folders.build_root() / "proof/unit"
        for folder in ("other/unit/work", "proof/departed/work", ".hidden/unit"):
            (self.workspace / folder).mkdir(parents=True)
        (self.workspace / "proof/empty").mkdir()
        _ = (units / "fresh/.git").write_text("damaged")
        (units / "ahead/.git").unlink()
        self.git(units / "ahead", "init", "-q")
        for name, change in (("synced", '"unit": "departed"'), ("changed", "{")):
            record = write_worktree_record(records, units / name, self.source, output_folder / name)
            _ = record.write_text(record.read_text().replace('"unit": "unit"', change) if name == "synced" else change)
        landed = write_worktree_record(records, units / "landed", self.source, output_folder / "landed")
        landed.unlink()
        landed.symlink_to("missing")
        staff_file = Path(os.environ["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        runner_id, owner_id = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        runner = staff.StaffRow(runner_id, "test_showrunner", "trial", staff.StaffRoot(), current_session=runner_id)
        owner = staff.StaffRow(
            owner_id, "test_unit", "trial-unit", staff.ReportsTo(runner_id),
            unit_type=staff.UnitDetails("direct"), current_session=owner_id)
        _ = staff_file.write_text(replace(snapshot, rows=(*snapshot.rows, runner, owner)).encode())
        trial = units / "trial"
        self.git(self.source, "worktree", "add", "-q", "-b", "trial", str(trial), "origin/main")
        worktrees.write_record(worktrees.new_record(trial, "trial", self.source, "", owner.name, "main"))
        printed = self.sweep("report")
        for path, reason in (
                (self.workspace / "other", f"{self.base / 'rust/other'}: no main checkout for 'other'"),
                (self.workspace / "proof/departed", "no staff unit has this name, so only a worktree that a different unit claims gets a check\n"),
                (units / "fresh", "cannot read the Git data of the worktree: "),
                (units / "ahead", f"the folder belongs to a different repository: {units / 'ahead/.git'}"),
                (units / "synced", f"the worktree record names 'departed', and no unit with this name has a folder in {units.parent}"),
                (trial, f"the worktree record names 'trial-unit', and no unit with this name has a folder in {units.parent}"),
                (units / "changed", "cannot read the worktree record: "),
                (units / "landed", "the worktree record is a link that names no file\n")):
            with self.subTest(path=path):
                self.assertEqual(printed.count(f"kept {str(path)!r}: {reason}"), 1, printed)
        self.assertNotIn(".hidden", printed)
        self.assertNotIn(str(self.workspace / "proof/empty"), printed)
        self.assertNotIn(str(self.workspace / "other/unit"), printed)
        self.assertNotIn("kept for a manual removal list", printed)
        Path(os.environ["STAFF_FILE"]).unlink()
        self.assertIn("kept every finished worktree: cannot read staff record", self.sweep("report"))

    def commit_file(self, name: str) -> None:
        """Commit a new file in the landed worktree, and push its branch."""
        landed = self.workspace / "proof/unit/landed"
        _ = (landed / name).write_text(CANARY)
        self.git(landed, "add", name)
        self.git(landed, "commit", "-q", "-m", f"Add {name}")
        self.git(landed, "push", "-q", "origin", "landed")

    def pick_landed(self, *, built: bool = False) -> Path:
        """Put a new change of the landed worktree on main in another commit."""
        landed = self.push_landed(built=built)
        self.commit_file("picked")
        self.git(self.source, "merge", "-q", "--ff-only", "origin/main")
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", "Other work")
        self.git(self.source, "cherry-pick", "landed")
        self.git(self.source, "push", "-q", "origin", "main")
        return landed

    def land_synced(self) -> Path:
        """Put a commit of the synced worktree on main."""
        synced = self.workspace / "proof/unit/synced"
        self.git(synced, "fetch", "-q", "origin")
        self.git(synced, "merge", "-q", "--ff-only", "origin/main")
        self.git(synced, "commit", "-q", "--allow-empty", "-m", "Land more work")
        self.git(synced, "push", "-q", "origin", "HEAD:main")
        return synced

    def refuse_pushes(self) -> Path:
        """Make origin refuse each push and each deletion until the hook is removed."""
        hook = self.base / "proof.git/hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        _ = hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def no_approval_of_equal_changes(self) -> AbstractContextManager[object]:
        def fault(kind: removal_approval.RemovalKind) -> str:
            return "no approval" if kind is removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL else ""

        return mock.patch.object(removal_approval, "approval_fault", fault)

    def test_equal_changes_only_on_the_origin_branch_wait_for_the_command_of_a_person(self) -> None:
        landed = self.pick_landed()
        picked = worktrees.git(landed, "rev-parse", "HEAD").stdout.strip()
        self.git(landed, "reset", "-q", "--hard", "origin/main")
        printed = self.sweep("remove")
        self.assertIn(f"kept for a manual removal list: {landed} (sweep, finished worktree)\n", printed)
        self.assertIn(f"kept {str(landed)!r}: landed: work has not reached main (origin): {picked}\n", printed)
        self.assertEqual(self.parts(), (True, False, True, True), printed)
        scan = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.base),))
        with (mock.patch.object(checkout_safety, "process_directories", return_value=scan),
              redirect_stdout(io.StringIO()) as output_text):
            self.assertEqual(finished_worktrees.finish_command(landed), 0, output_text.getvalue())
        self.assertEqual(self.parts(), (False, False, False, False), output_text.getvalue())

    def test_finish_does_not_adopt_another_branch_that_has_only_equal_changes(self) -> None:
        landed = self.pick_landed()
        self.git(landed, "switch", "-q", "-c", "other")
        kept = finished_worktrees.finish(landed, accept_equal_changes=False)
        assert isinstance(kept, worktrees.Kept)
        self.assertIn("HEAD is refs/heads/other, not the recorded branch landed: other: work has not reached main",
                      kept.reason)
        self.assertEqual(self.parts(), (True, False, True, True))

    def test_a_worktree_with_its_changes_on_main_in_other_commits_ends_and_its_line_says_so(self) -> None:
        landed = self.pick_landed()
        printed = self.sweep("remove")
        self.assertIn(f"kept for a manual removal list: {landed} "
                      + "(sweep, finished worktree, its changes are on main in other commits)\n", printed)
        self.assertEqual(self.parts(), (False, False, False, False), printed)

    def test_a_worktree_that_is_now_of_the_other_kind_stays(self) -> None:
        kinds = removal_approval.RemovalKind
        listed = sweep.finished_worktree_rows
        for old, new, pick in ((kinds.FINISHED_WORKTREE_EQUAL, kinds.FINISHED_WORKTREE, self.push_landed),
                               (kinds.FINISHED_WORKTREE, kinds.FINISHED_WORKTREE_EQUAL, self.pick_landed)):
            def list_as_old(plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                            scope: finished_output.SweepScope, kind: removal_approval.RemovalKind = old,
                            ) -> list[sweep.FinishedWorktree]:
                return [replace(row, kind=kind) for row in listed(plan, scope=scope) if row.path == landed]

            with self.subTest(new=new.value), mock.patch.object(sweep, "finished_worktree_rows", list_as_old):
                landed = pick()
                printed = self.sweep("remove")
                self.assertIn(f"kept {str(landed)!r}: it is now of the kind {new.value}\n", printed)
                self.assertEqual(self.parts(), (True, False, True, True), printed)

    def test_a_started_end_with_equal_changes_waits_for_the_approval_of_its_kind(self) -> None:
        landed = self.pick_landed()
        hook = self.refuse_pushes()
        printed = self.sweep("remove", status=1)
        self.assertEqual(self.parts(), (False, False, True, True), printed)
        hook.unlink()

        with self.no_approval_of_equal_changes():
            printed = self.sweep("remove")
        self.assertIn(f"{landed} (sweep, {sweep.FINISHED_WORKTREE_EQUAL_REASON}, the checkout is removed)\n", printed)
        self.assertIn("finished worktree sweep: report only. no approval.\n", printed)
        self.assertEqual(self.parts(), (False, False, True, True), printed)
        printed = self.sweep("remove")
        self.assertEqual(self.parts(), (False, False, False, False), printed)

    def test_a_marker_without_a_kind_ends_as_a_finished_worktree_and_a_wrong_kind_keeps_the_branches(self) -> None:
        # A second failure sends a notice.
        _ = self.enterContext(mock.patch.object(sweep, "send_sweep_keep", return_value=True))
        landed = self.push_landed()
        hook = self.refuse_pushes()
        printed = self.sweep("remove", status=1)
        self.assertEqual(self.parts(), (False, False, True, True), printed)
        hook.unlink()
        marker = sweep.worktree_end_marker(landed)
        for kind in ("unknown", removal_approval.RemovalKind.SESSION.value, removal_approval.RemovalKind.UNUSED_PICTURE.value,
                     removal_approval.RemovalKind.LEFT_LIST_BASE.value):
            with self.subTest(kind=kind):
                _ = marker.write_text(f"{landed}\n{kind}")
                printed = self.sweep("remove")
                self.assertIn(f"cannot read the worktree end of {marker}: ", printed)
                self.assertEqual(self.parts(), (False, False, True, True), printed)
                self.assertTrue(marker.exists())
        _ = marker.write_text(str(landed))

        with self.no_approval_of_equal_changes():
            printed = self.sweep("remove")
        self.assertIn(f"{landed} (sweep, finished worktree, the checkout is removed)\n", printed)
        self.assertEqual(self.parts(), (False, False, False, False), printed)

    def test_a_started_end_keeps_its_branches_when_the_origin_branch_has_only_equal_changes(self) -> None:
        # A second failure sends a notice.
        _ = self.enterContext(mock.patch.object(sweep, "send_sweep_keep", return_value=True))
        landed = self.pick_landed()
        picked = worktrees.git(landed, "rev-parse", "HEAD").stdout.strip()
        self.git(landed, "reset", "-q", "--hard", "origin/main")
        self.git(landed, "push", "-q", "--force", "origin", "landed")
        hook = self.refuse_pushes()
        printed = self.sweep("remove", status=1)
        self.assertEqual(self.parts(), (False, False, True, True), printed)
        hook.unlink()
        self.git(self.source, "push", "-q", "--force", "origin", f"{picked}:refs/heads/landed")

        printed = self.sweep("remove", status=1)
        self.assertIn(f"kept {str(landed)!r}: landed: work has not reached main (origin): {picked}\n", printed)
        self.assertEqual(self.parts(), (False, False, True, True), printed)
        equal = removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL
        _ = sweep.worktree_end_marker(landed).write_text(f"{landed}\n{equal.value}")
        printed = self.sweep("remove")
        self.assertEqual(self.parts(), (False, False, False, False), printed)

    def test_a_commit_made_during_the_proof_keeps_the_worktree(self) -> None:
        landed = self.pick_landed()
        prove = equal_changes.on_main
        results: list[bool] = []

        def prove_then_commit(repository: Path, tip: str, main: str) -> bool:
            proved = prove(repository, tip, main)
            if repository == landed:
                results.append(proved)
                self.git(landed, "commit", "-q", "--allow-empty", "-m", "Late work")
            return proved

        with mock.patch.object(equal_changes, "on_main", prove_then_commit):
            printed = self.sweep("remove")
        self.assertEqual(results, [True])
        self.assertIn(f"kept {landed}: {checkout_safety.WorktreeKeepReason.AWAITING_MAIN.value}\n", printed)
        self.assertEqual(self.parts(), (True, False, True, True), printed)

    def test_one_more_commit_on_the_origin_branch_keeps_a_worktree_with_its_changes_on_main(self) -> None:
        landed = self.pick_landed(built=True)
        self.commit_file("more")
        more = worktrees.git(landed, "rev-parse", "HEAD").stdout.strip()
        self.git(landed, "reset", "-q", "--hard", "HEAD~1")
        printed = self.sweep("remove")
        self.assertIn(f"kept {str(landed)!r}: landed: work has not reached main (origin): {more}\n", printed)
        self.assertEqual(self.parts(), (True, True, True, True), printed)

    def test_a_refused_deletion_on_origin_gives_a_notice_and_the_next_sweep_ends_the_branches(self) -> None:
        landed = self.push_landed()
        hook = self.refuse_pushes()
        with mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send:
            for notices in (0, 1, 1):
                printed = self.sweep("remove", status=1)
                self.assertEqual(self.parts(), (False, False, True, True), printed)
                self.assertEqual(send.call_count, notices, printed)
            assert send.call_args is not None
            rows = cast(tuple[tuple[Path, str], ...], send.call_args.args[0])
            self.assertEqual([path for path, _ in rows if path == landed], [landed])
            hook.unlink()
            printed = self.sweep("remove")
        self.assertEqual(self.parts(), (False, False, False, False), printed)
        self.assertFalse(worktree_records.record_file(landed).exists())
        self.assertFalse(sweep.worktree_end_marker(landed).exists())
        records = "".join(path.read_text() for path in (self.base / "buildlog").rglob("*.jsonl"))
        self.assertEqual(records.count(json.dumps(str(landed))), 1, records)

    def test_an_origin_without_an_answer_keeps_every_part_and_gives_a_notice(self) -> None:
        landed = self.push_landed(built=True)
        origin = self.base / "proof.git"
        with mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send:
            _ = origin.rename(self.base / "offline.git")
            for _index in range(2):
                printed = self.sweep("remove")
                self.assertIn(f"kept {str(landed)!r}: landed: ", printed)
            _ = (self.base / "offline.git").rename(origin)
            self.assertEqual(self.parts(), (True, True, True, True))
            assert send.call_args is not None
            rows = cast(tuple[tuple[Path, str], ...], send.call_args.args[0])
            self.assertIn(landed, [path for path, _ in rows])

    def test_an_origin_that_hangs_keeps_every_part_after_the_time_limit(self) -> None:
        landed = self.push_landed(built=True)
        self.git(self.source, "remote", "set-url", "origin", "ssh://fixture.invalid/proof.git")
        with (mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": "sh -c 'sleep 60' fixture"}),
              mock.patch.object(build_folders, "repository_git_timeout", return_value=2),
              mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send):
            began = time.monotonic()
            for notices in (0, 1):
                printed = self.sweep("remove")
                self.assertRegex(printed, rf"kept '{re.escape(str(landed))}': landed: .*timed out after 2 seconds")
                _ = self.assert_notice(send, landed, notices, printed)
            self.assertLess(time.monotonic() - began, 50)
        self.assertEqual(self.parts(), (True, True, True, True))

    def test_an_origin_that_hangs_is_read_once_for_all_finished_worktrees_of_its_repository(self) -> None:
        landed = self.push_landed(built=True)
        later = landed.with_name("later")
        built = output(build_folders.build_root(), "later")
        self.git(self.source, "worktree", "add", "-q", "-b", "later", str(later), "origin/main")
        record = write_worktree_record(self.base / ".local/state/worktrees", later, self.source,
                                       build_folders.build_root() / "proof/unit/later")
        self.git(later, "commit", "-q", "--allow-empty", "-m", "Land more work")
        self.git(later, "push", "-q", "origin", "HEAD:main", "later")
        reads, ssh = self.base / "reads", self.base / "hanging-ssh"
        _ = ssh.write_text(f"#!/bin/sh\necho read >> '{reads}'\nsleep 60\n")
        ssh.chmod(0o755)
        self.git(self.source, "remote", "set-url", "origin", "ssh://fixture.invalid/proof.git")
        with (mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": str(ssh), "GIT_SSH_VARIANT": "simple"}),
              mock.patch.object(build_folders, "repository_git_timeout", return_value=2)):
            printed = self.sweep("remove")
        self.assertEqual(reads.read_text(), "read\n", printed)
        self.assertRegex(printed, rf"kept '{re.escape(str(landed))}': landed: .*timed out after 2 seconds")
        self.assertIn(f"kept {str(later)!r}: a read of the origin of {self.source} reached the time limit in this sweep\n",
                      printed)
        self.assertEqual(self.parts(), (True, True, True, True))
        self.assertTrue(later.is_dir() and built.exists() and record.is_file())
        for repo in (self.source, self.base / "proof.git"):
            self.git(repo, "show-ref", "--verify", "-q", "refs/heads/later")

    def test_other_commits_on_the_origin_branch_keep_every_part_and_give_a_notice(self) -> None:
        landed = self.push_landed(built=True)
        self.git(landed, "commit", "-q", "--allow-empty", "-m", "Work of another machine")
        self.git(landed, "push", "-q", "origin", "landed")
        self.git(landed, "reset", "-q", "--hard", "HEAD~1")
        with mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send:
            for notices in (0, 1):
                printed = self.sweep("remove")
                self.assertEqual(self.parts(), (True, True, True, True), printed)
                reason = self.assert_notice(send, landed, notices, printed)
        self.assertIn("work has not reached main (origin)", reason)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_head_that_is_not_on_the_recorded_branch_keeps_every_part_with_the_same_reason_in_both_outputs(self) -> None:
        landed = self.push_landed(built=True)
        record = worktree_records.record_file(landed).read_text()
        for command, head in ((("switch", "-q", "-c", "other"), "refs/heads/other"),
                              (("switch", "-q", "--detach"), "detached")):
            with self.subTest(head=head):
                self.git(landed, *command)
                reason = f"HEAD is {head}; expected refs/heads/landed"
                printed = self.sweep("remove")
                self.assertIn(f"kept {str(landed)!r}: {reason}\n", printed)
                self.assertEqual(self.parts(), (True, True, True, True), printed)
                self.git(self.source, "show-ref", "--verify", "-q", "refs/heads/other")
                self.assertEqual(worktree_records.record_file(landed).read_text(), record)
                with redirect_stdout(listed := io.StringIO()):
                    self.assertEqual(sweep.first_run_main(["finished-worktree"]), 0)
                self.assertIn(f"{landed}\tnot measured\tfinished worktree\n\tstays: {reason}\n", listed.getvalue())

    def test_a_worktree_outside_the_publication_roots_stays(self) -> None:
        landed = self.push_landed(built=True)
        names = build_folders.publication_names

        def outside(paths: Sequence[Path]) -> tuple[build_folders.PublicationName, ...]:
            return () if paths == (landed,) else names(paths)

        row = sweep.FinishedWorktree(self.source, landed.parent, landed)
        _ = self.sweep("report")
        with mock.patch.object(build_folders, "publication_names", outside), redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(sweep.remove_finished_worktree(row), 1)
            with self.assertRaisesRegex(ValueError, "the worktree is outside the publication roots"):
                _ = sweep.WorktreeEndCheck(row).before_lock()
        self.assertEqual(printed.getvalue(), f"kept {str(landed)!r}: the worktree is outside the publication roots\n")
        self.assertEqual(self.parts(), (True, True, True, True))

    def push_locked_folder(self) -> Path:
        """Put a folder with one file on main and on the landed branch."""
        landed = self.workspace / "proof/unit/landed"
        locked = landed / "locked"
        locked.mkdir()
        _ = (locked / "file").write_text(CANARY)
        self.git(landed, "add", "locked/file")
        self.git(landed, "commit", "-q", "-m", "Add a folder")
        self.git(landed, "push", "-q", "origin", "HEAD:main")
        _ = self.push_landed()
        return locked

    @unittest.skipIf(os.geteuid() == 0, "root can change a read-only folder")
    def test_a_checkout_that_git_removed_only_in_part_gives_a_notice_and_keeps_its_rest(self) -> None:
        self.check_partial_removal(git_entry=False)

    @unittest.skipIf(os.geteuid() == 0, "root can change a read-only folder")
    def test_a_partial_removal_that_leaves_the_git_entry_gives_the_same_notice(self) -> None:
        self.check_partial_removal(git_entry=True)

    def check_partial_removal(self, *, git_entry: bool) -> None:
        locked = self.push_locked_folder()
        landed = locked.parent
        locked.chmod(0o555)
        _ = self.addCleanup(lambda: locked.chmod(0o755) if locked.exists() else None)
        remove = finished_worktrees.git_remove_checkout

        def remove_in_part(path: Path, repo: Path, *, discard: bool) -> finished_worktrees.CheckoutRemovalFailed | None:
            link = (path / ".git").read_text()
            failed = remove(path, repo, discard=discard)
            # Git deletes in the order of the folder entries, which each file system chooses.
            if git_entry:
                _ = (path / ".git").write_text(link)
            else:
                (path / ".git").unlink(missing_ok=True)
            return failed

        with (mock.patch.object(finished_worktrees, "git_remove_checkout", remove_in_part),
              mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send):
            for status, notices in ((1, 0), (0, 1), (0, 1)):
                printed = self.sweep("remove", status=status)
                self.assertEqual((landed / ".git").exists(), git_entry, printed)
                self.assertEqual((locked / "file").read_text(), CANARY)
                self.assertEqual(self.parts(), (True, False, True, True), printed)
                self.assertTrue(sweep.worktree_end_marker(landed).exists())
                reason = self.assert_notice(send, landed, notices, printed)
            self.assertIn("removed only a part of the checkout", reason)
            # A person removes the rest. The next sweep ends the branches and deletes the lock of the checkout.
            locked.chmod(0o755)
            shutil.rmtree(landed)
            self.assertTrue(landed.with_name("landed.lock").is_file())
            printed = self.sweep("remove")
        self.assertEqual(self.parts(), (False, False, False, False), printed)
        self.assertEqual(list(landed.parent.glob("landed*")), [])

    def test_a_removal_that_stops_before_git_ends_the_registration_gives_a_notice_and_keeps_the_branches(self) -> None:
        locked = self.push_locked_folder()
        landed = locked.parent

        def stop(path: Path, _repo: Path, *, discard: bool) -> finished_worktrees.CheckoutRemovalFailed:
            # A signal ends Git after its first deletions.
            self.assertFalse(discard)
            (locked / "file").unlink()
            return finished_worktrees.CheckoutRemovalFailed(path, "git worktree remove: exit -9")

        with (mock.patch.object(finished_worktrees, "git_remove_checkout", stop),
              mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send):
            for status, notices in ((1, 0), (0, 1), (0, 1)):
                printed = self.sweep("remove", status=status)
                self.git(landed, "rev-parse", "--verify", "-q", "HEAD")
                self.assertEqual(self.parts(), (True, False, True, True), printed)
                self.assertFalse(sweep.worktree_end_marker(landed).exists())
                reason = self.assert_notice(send, landed, notices, printed)
        self.assertEqual(reason, finished_worktrees.WorktreeKeepReason.DIRTY.value)

    def test_a_marker_of_a_healthy_checkout_goes_at_the_listing_but_not_in_a_dry_run(self) -> None:
        kept = self.workspace / "proof/unit/synced"
        marker = sweep.worktree_end_marker(kept)
        marker.parent.mkdir(parents=True, exist_ok=True)
        _ = marker.write_text(str(kept))
        _ = self.sweep("report", dry_run=True)
        self.assertTrue(marker.exists())
        _ = self.sweep("report")
        self.assertFalse(marker.exists())
        self.assertTrue((kept / ".git").exists())

    def test_a_marker_stays_when_git_cannot_tell_if_the_checkout_is_registered(self) -> None:
        landed = self.push_landed()
        marker = sweep.worktree_end_marker(landed)
        marker.parent.mkdir(parents=True, exist_ok=True)
        _ = marker.write_text(str(landed))
        reason = "cannot tell if Git registers the checkout: the fixture gives no list"
        row = sweep.FinishedWorktree(self.source, landed.parent, landed)
        with (mock.patch.object(worktrees, "linked_trees", side_effect=OSError("the fixture gives no list")),
              mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send):
            for notices in (0, 1):
                printed = self.sweep("report")
                self.assertIn(f"kept {landed}: {reason}\n", printed)
                self.assertEqual(self.assert_notice(send, landed, notices, printed), "" if not notices else reason)
                self.assertTrue(marker.exists())
            with (mock.patch.object(finished_worktrees, "finish", return_value=worktrees.Kept(landed, "a fixture reason")),
                  redirect_stdout(io.StringIO()) as output_text):
                self.assertEqual(sweep.remove_finished_worktree(row), 0)
        self.assertIn(f"kept {str(landed)!r}: {reason}\n", output_text.getvalue())
        self.assertTrue(marker.exists())
        self.assertTrue((landed / ".git").exists())

    def test_a_head_that_changes_inside_finish_keeps_every_part(self) -> None:
        landed = self.push_landed(built=True)
        remove = finished_worktrees.remove_checkout

        def switch_first(path: Path, saved: worktree_records.WorktreeRecord, checked: finished_worktrees.CheckedFinish,
                         *, discard: bool, recheck: finished_worktrees.RemovalRecheck | None,
                         ) -> worktrees.Kept | finished_worktrees.UncommittedWork | None:
            # The first HEAD check and the read of origin are complete.
            self.git(path, "switch", "-q", "-c", "other")
            return remove(path, saved, checked, discard=discard, recheck=recheck)

        with mock.patch.object(finished_worktrees, "remove_checkout", switch_first):
            printed = self.sweep("remove")
        self.assertIn(f"kept {str(landed)!r}: HEAD is refs/heads/other; expected refs/heads/landed\n", printed)
        self.assertEqual(self.parts(), (True, True, True, True), printed)
        self.assertFalse(sweep.worktree_end_marker(landed).exists())

    def test_a_head_that_changes_in_the_reservation_release_keeps_every_part(self) -> None:
        from scripts.direct import phase_reservation

        landed = self.push_landed(built=True)

        def release(checkout: Path, *_arguments: object, **_options: object) -> list[str]:
            self.git(checkout, "switch", "-q", "--detach")
            self.git(checkout, "commit", "-q", "--allow-empty", "-m", "Work without a branch")
            return []

        with mock.patch.object(phase_reservation, "release_before_removal", release):
            printed = self.sweep("remove")
        self.assertIn(f"kept {str(landed)!r}: HEAD is detached; expected refs/heads/landed\n", printed)
        self.assertEqual(self.parts(), (True, True, True, True), printed)
        self.assertFalse(sweep.worktree_end_marker(landed).exists())

    def test_a_marker_stays_when_the_repository_of_a_checkout_is_absent(self) -> None:
        landed = self.push_landed()
        marker = sweep.worktree_end_marker(landed)
        marker.parent.mkdir(parents=True, exist_ok=True)
        _ = marker.write_text(str(landed))
        _ = self.source.rename(self.base / "moved")
        notices = sweep.SweepNotices()
        token = sweep.SWEEP_NOTICES.set(notices)
        try:
            with redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(sweep.unfinished_worktree_ends(removal_guard.RemovalList(removal_guard.Tool.BUILD)), [])
        finally:
            sweep.SWEEP_NOTICES.reset(token)
        self.assertIn(f"kept {landed}: cannot tell if Git registers the checkout: ", printed.getvalue())
        self.assertNotIn("remove the rest by hand", printed.getvalue())
        self.assertIn(landed, notices.failures)
        self.assertTrue(marker.exists())

    def test_the_reservation_release_runs_without_the_move_lock(self) -> None:
        from scripts.direct import phase_reservation

        landed = self.push_landed()
        released: list[Path] = []

        def release(checkout: Path, *_arguments: object, **_options: object) -> list[str]:
            # A second take of a held move lock fails, also in one process.
            with worktrees.move_lock():
                released.append(checkout)
            return []

        with mock.patch.object(phase_reservation, "release_before_removal", release):
            printed = self.sweep("remove")
        self.assertEqual(released, [landed], printed)
        self.assertEqual(self.parts(), (False, False, False, False), printed)

    def test_an_unreadable_record_of_a_started_end_gives_a_notice(self) -> None:
        gone = self.workspace / "proof/unit/gone"
        _ = write_worktree_record(self.base / ".local/state/worktrees", gone, self.source, self.output).write_text("{")
        marker = sweep.worktree_end_marker(gone)
        marker.parent.mkdir(parents=True, exist_ok=True)
        _ = marker.write_text(str(gone))
        with mock.patch.object(sweep, "send_sweep_keep", return_value=True) as send:
            for notices in (0, 1):
                printed = self.sweep("report")
                reason = self.assert_notice(send, gone, notices, printed)
        self.assertIn("cannot read the worktree end of ", reason)

    def test_an_exception_in_a_finish_by_hand_restores_the_recorded_branch(self) -> None:
        landed = self.push_landed()
        self.git(landed, "switch", "-q", "-c", "other")
        record = worktree_records.checkout_record(landed)

        def stop(path: Path, *_arguments: object, **_options: object) -> None:
            adopted = worktree_records.checkout_record(path)
            self.assertEqual(adopted and adopted.branch, "other")
            raise OSError("the fixture stops the removal")

        with (mock.patch.object(finished_worktrees, "check_finish",
                                return_value=finished_worktrees.CheckedFinish(staff.snapshot())),
              mock.patch.object(finished_worktrees, "remove_checkout", stop),
              self.assertRaisesRegex(OSError, "the fixture stops the removal")):
            _ = finished_worktrees.finish(landed, accept_equal_changes=False)
        self.assertEqual(worktree_records.checkout_record(landed), record)

    def test_a_worktree_that_becomes_a_unit_home_inside_finish_stays(self) -> None:
        landed = self.push_landed(built=True)
        record = Path(os.environ["STAFF_FILE"])
        remove = finished_worktrees.remove_checkout

        def move_home_first(path: Path, saved: worktree_records.WorktreeRecord, checked: finished_worktrees.CheckedFinish,
                            *, discard: bool, recheck: finished_worktrees.RemovalRecheck | None,
                            ) -> worktrees.Kept | finished_worktrees.UncommittedWork | None:
            # The checks of finish are complete. Only the check inside the locks sees the new home.
            _ = record.write_text(record.read_text().replace(str(landed.with_name("home")), str(landed)))
            return remove(path, saved, checked, discard=discard, recheck=recheck)

        with mock.patch.object(finished_worktrees, "remove_checkout", move_home_first):
            printed = self.sweep("remove")
        self.assertIn(f"kept {str(landed)!r}: it is no longer a finished worktree\n", printed)
        self.assertEqual(self.parts(), (True, True, True, True), printed)

    def test_a_finished_worktree_without_a_record_stays_with_the_reason(self) -> None:
        landed = self.push_landed(built=True)
        worktree_records.record_file(landed).unlink()
        printed = self.sweep("remove")
        self.assertIn(f"kept {str(landed)!r}: the worktree has no record from worktrees.py make\n", printed)
        self.assertEqual(self.parts(), (True, True, True, True))

    def test_a_sweep_ends_the_finished_worktrees_before_it_judges_the_build_folders(self) -> None:
        _ = self.push_landed()
        build_folders.build_root().mkdir(parents=True, exist_ok=True)
        judge = finished_output.finished_build_folders
        seen: list[tuple[bool, bool, bool, bool]] = []

        def observe(root: Path, plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float, *,
                    scope: finished_output.SweepScope) -> finished_output.FinishedBuildFolders:
            seen.append(self.parts())
            return judge(root, plan, cutoff, scope=scope)

        def judged(root: Path, plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float,
                   **options: object) -> finished_output.FinishedBuildFolders:
            return observe(root, plan, cutoff, scope=cast(finished_output.SweepScope, options["scope"]))

        with mock.patch.object(finished_output, "finished_build_folders", judged):
            printed = self.sweep("remove")
        self.assertEqual(seen, [(False, False, False, False)], printed)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_worktree_with_equal_changes_is_only_on_the_first_run_list_of_its_own_kind(self) -> None:
        landed = self.pick_landed()
        _ = self.sweep("report")
        for kind, shown in ((removal_approval.RemovalKind.FINISHED_WORKTREE, False),
                            (removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL, True)):
            with self.subTest(kind=kind.value), self.fixed_machine("report"), redirect_stdout(printed := io.StringIO()):
                self.assertEqual(sweep.first_run_main([kind.value]), 0)
                self.assertEqual(f"{landed}\tnot measured\tfinished worktree, its changes are on main in other commits\n"
                                 in printed.getvalue(), shown)
                self.assertEqual("\tbranch here and on origin: landed\n" in printed.getvalue(), shown)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_the_first_run_list_names_the_four_parts_of_each_finished_worktree(self) -> None:
        landed = self.push_landed(built=True)
        _ = self.sweep("report")
        with self.fixed_machine("report"), redirect_stdout(printed := io.StringIO()):
            self.assertEqual(sweep.first_run_main(["finished-worktree"]), 0)
        self.assertIn("(finished worktrees: the checkout, the build folder, the local branch and the branch on origin)",
                      printed.getvalue())
        self.assertRegex(printed.getvalue(), rf"(?m)^{re.escape(str(landed))}\tnot measured\tfinished worktree\n"
                         + rf"\tbuild folder: {re.escape(str(self.output))}\t\d+\.\d\d GiB\n"
                         + r"\tbranch here and on origin: landed$")

    def first_run_of(self, *names: str, kind: removal_approval.RemovalKind = removal_approval.RemovalKind.FINISHED_WORKTREE,
                     ) -> tuple[list[str], list[str]]:
        """Give the printed lines of first-run for a list of these worktrees, and the build folders that it measured."""
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        for name in names:
            path = self.workspace / "proof/unit" / name
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, 0, sweep.FinishedWorktree(path, path, path, kind).reason)
        listing = plan.publish()
        _ = listing.with_name(sweep.FULL_SWEEP_REPORT).write_text(f"{listing.name}\n")
        measured: list[str] = []
        measure = filesystem.directory_blocks

        def blocks(directory: str, *, on_error: Callable[[OSError], None]) -> int:
            measured.append(directory)
            return 3 * 2**29 if measure(directory, on_error=on_error) else 0

        with (self.fixed_machine("report"), mock.patch.object(sweep, "directory_blocks", blocks),
              redirect_stdout(printed := io.StringIO())):
            self.assertEqual(sweep.first_run_main([kind.value]), 0)
        lines = printed.getvalue().splitlines()
        mark = hashlib.sha256(listing.read_bytes()).hexdigest()[:12]
        self.assertTrue(lines[-1].endswith(f" ({kind.value} {mark})"), lines[-1])
        return lines, measured

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_the_list_line_counts_the_worktrees_that_go_and_the_size_of_their_build_folders(self) -> None:
        _ = self.push_landed(built=True)
        _ = self.land_synced()
        # home has no worktree record, so it stays. synced goes and has no build folder.
        stays = output(build_folders.build_root(), "home")
        lines, measured = self.first_run_of("landed", "synced", "home")
        total = "3 rows, 2 go now and 1 stay, 1.50 GiB of build folders"
        self.assertIn(f"total: {total}", lines)
        self.assertTrue(lines[-1].startswith(f"{removal_approval.RemovalKind.FINISHED_WORKTREE.words}: {total} ("), lines[-1])
        self.assertIn(f"\tbuild folder: {self.output}\t1.50 GiB", lines)
        self.assertIn("\tbuild folder: none", lines)
        self.assertIn("\tstays: the worktree has no record from worktrees.py make", lines)
        self.assertEqual(measured, [str(self.output)])
        self.assertTrue(stays.is_dir())
        self.assertIn("total: 2 rows, 1 go now and 1 stay, no build folders to remove", self.first_run_of("synced", "home")[0])
        # A folder that holds only empty folders is measured.
        (build_folders.build_root() / "proof/unit/synced/test-runs").mkdir(parents=True)
        self.assertIn("total: 1 rows, 1 go now and 0 stay, 0.00 GiB of build folders", self.first_run_of("synced")[0])

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_listed_worktree_that_is_now_of_the_other_kind_stays_and_does_not_count(self) -> None:
        plain, equal = removal_approval.RemovalKind.FINISHED_WORKTREE, removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL
        landed, synced = self.pick_landed(built=True), self.land_synced()
        closed = output(build_folders.build_root(), "synced")
        for kind, goes, folder, other in ((equal, landed, self.output, plain), (plain, synced, closed, equal)):
            with self.subTest(kind=kind.value):
                lines, measured = self.first_run_of("landed", "synced", kind=kind)
                total = "2 rows, 1 go now and 1 stay, 1.50 GiB of build folders"
                self.assertIn(f"total: {total}", lines)
                self.assertTrue(lines[-1].startswith(f"{kind.words}: {total} ("), lines[-1])
                self.assertIn(f"\tbranch here and on origin: {goes.name}", lines)
                self.assertIn(f"\tstays: it is now of the kind {other.value}", lines)
                self.assertEqual(measured, [str(folder)])

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_listed_worktree_that_is_no_longer_finished_stays_and_does_not_count(self) -> None:
        landed = self.pick_landed(built=True)

        def check(reason: str) -> None:
            for kind in sweep.FINISHED_WORKTREE_RULES:
                with self.subTest(kind=kind.value, reason=reason):
                    lines, measured = self.first_run_of("landed", kind=kind)
                    self.assertIn(f"\tstays: {reason}", lines)
                    self.assertIn("total: 1 rows, 0 go now and 1 stay, no build folders to remove", lines)
                    self.assertEqual(measured, [])

        changed = landed / "new.txt"
        _ = changed.write_text(CANARY)
        check("it is no longer a finished worktree")
        changed.unlink()
        _ = self.unit_run().write_text('{"open_phases":[{"id":"landed"}]}')
        check("it is no longer a finished worktree (open phase landed of unit names no worktree)")

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_listed_worktree_that_the_removal_keeps_does_not_count(self) -> None:
        landed = self.push_landed(built=True)
        self.git(landed, "commit", "-q", "--allow-empty", "-m", "Work that is only on the origin branch")
        ahead = worktrees.git(landed, "rev-parse", "HEAD").stdout.strip()
        self.git(landed, "push", "-q", "origin", "landed")
        self.git(landed, "reset", "-q", "--hard", "HEAD~1")
        reason = f"landed: work has not reached main (origin): {ahead}"
        lines, measured = self.first_run_of("landed")
        self.assertIn(f"\tstays: {reason}", lines)
        self.assertIn("total: 1 rows, 0 go now and 1 stay, no build folders to remove", lines)
        self.assertEqual(measured, [])
        self.assertIn(f"kept {str(landed)!r}: {reason}\n", self.sweep("remove"))
        self.assertEqual(self.parts(), (True, True, True, True))

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_file_of_a_person_in_the_output_keeps_all_four_parts_and_does_not_count(self) -> None:
        landed = self.push_landed(built=True)
        _ = (self.output / "times.txt").write_text(CANARY)
        reason = (f"the build output {self.output} stays: no build tool makes these names: times.txt. "
                  + f"Move them out of the build output, then run worktrees.py finish {landed} again.")
        lines, measured = self.first_run_of("landed")
        self.assertIn(f"\tstays: {reason}", lines)
        self.assertIn("total: 1 rows, 0 go now and 1 stay, no build folders to remove", lines)
        self.assertEqual(measured, [])
        self.assertIn(f"kept {str(landed)!r}: {reason}\n", self.sweep("remove"))
        for discard, line in ((False, reason), (True, reason.replace("finish ", "finish --discard "))):
            with self.subTest(discard=discard):
                self.assertEqual(finished_worktrees.finish(landed, accept_equal_changes=True, discard=discard),
                                 worktrees.Kept(landed, line))
                self.assertEqual(self.parts(), (True, True, True, True))
        self.assertEqual((self.output / "times.txt").read_text(), CANARY)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_first_run_reads_an_origin_that_hangs_one_time(self) -> None:
        landed, synced = self.push_landed(), self.land_synced()
        reads, ssh = self.base / "reads", self.base / "hanging-ssh"
        _ = ssh.write_text(f"#!/bin/sh\necho read >> '{reads}'\nsleep 60\n")
        ssh.chmod(0o755)
        self.git(self.source, "remote", "set-url", "origin", "ssh://fixture.invalid/proof.git")
        with (mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": str(ssh), "GIT_SSH_VARIANT": "simple"}),
              mock.patch.object(build_folders, "repository_git_timeout", return_value=2)):
            lines, _measured = self.first_run_of(landed.name, synced.name)
        self.assertEqual(reads.read_text(), "read\n", lines)
        self.assertIn(f"\tstays: a read of the origin of {self.source} reached the time limit in this sweep", lines)
        self.assertIn("total: 2 rows, 0 go now and 2 stay, no build folders to remove", lines)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_a_listed_worktree_without_its_checkout_goes_only_with_a_started_end_of_its_kind(self) -> None:
        plain, equal = removal_approval.RemovalKind.FINISHED_WORKTREE, removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL
        landed = self.push_landed()
        self.git(self.source, "worktree", "remove", str(landed))
        _ = output(build_folders.build_root(), "landed")
        self.assertEqual(self.parts(), (False, True, True, True))
        marker = sweep.worktree_end_marker(landed)
        marker.parent.mkdir(parents=True, exist_ok=True)
        gone = "the checkout is gone, and no started removal of a sweep is open"
        lines, measured = self.first_run_of("absent", kind=plain)
        self.assertIn(f"\tstays: {gone}", lines)
        self.assertEqual(measured, [])
        for case, started, kind, reason in (
            ("same kind", plain, plain, ""), ("same kind", equal, equal, ""),
            ("other kind", plain, equal, f"a sweep started its removal as the kind {plain.value}"),
            ("other kind", equal, plain, f"a sweep started its removal as the kind {equal.value}"),
            ("no marker", None, plain, gone), ("no marker", None, equal, gone),
        ):
            with self.subTest(case=case, kind=kind.value):
                if started is None:
                    marker.unlink(missing_ok=True)
                else:
                    _ = marker.write_text(f"{landed}\n{started.value}")
                lines, measured = self.first_run_of("landed", kind=kind)
                if reason:
                    self.assertIn(f"\tstays: {reason}", lines)
                    self.assertIn("total: 1 rows, 0 go now and 1 stay, no build folders to remove", lines)
                else:
                    self.assertIn("total: 1 rows, 1 go now and 0 stay, 1.50 GiB of build folders", lines)
                self.assertEqual(measured, [] if reason else [str(self.output)])
        _ = marker.write_text(f"{landed}\n{plain.value}")
        closed = self.output / "debug/deps"
        closed.mkdir(mode=0)
        _ = self.addCleanup(closed.chmod, 0o755)
        if os.geteuid():
            self.assertIn("total: 1 rows, 1 go now and 0 stay, size not measured", self.first_run_of("landed")[0])
        _ = (self.output / "times.txt").write_text(CANARY)
        self.assertIn("\tstays: no build tool makes these names: times.txt. Move them out of the build output, "
                      + f"then run worktrees.py finish {landed} again.", self.first_run_of("landed")[0])

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_first_run_names_an_unreadable_work_record_one_time_before_the_rows(self) -> None:
        landed, synced = self.push_landed(), self.land_synced()
        _ = self.unit_run().write_text("{")
        lines, _measured = self.first_run_of("landed", "synced")
        faults = [index for index, line in enumerate(lines)
                  if line.startswith("cannot read the phase and worker task records of ")]
        rows = [lines.index(f"{path}\tnot measured\tfinished worktree") for path in (landed, synced)]
        self.assertEqual(len(faults), 1, lines)
        self.assertLess(faults[0], min(rows))
        self.assertIn("total: 2 rows, 0 go now and 2 stay, no build folders to remove", lines)

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    @unittest.skipIf(os.geteuid() == 0, "root can read each folder")
    def test_a_build_folder_that_cannot_be_read_keeps_the_worktree_and_has_no_measured_size(self) -> None:
        _ = self.push_landed(built=True)
        _ = self.land_synced()
        closed = output(build_folders.build_root(), "synced")
        part = closed / "debug"
        part.chmod(0)
        _ = self.addCleanup(lambda: part.chmod(0o755) if part.exists() else None)
        lines, measured = self.first_run_of("landed", "synced")
        self.assertIn("total: 2 rows, 1 go now and 1 stay, 1.50 GiB of build folders", lines)
        self.assertIn(f"\tstays: the build output {closed} is in use: the folder or a child holds a lease", lines)
        self.assertEqual(measured, [str(self.output)])
        self.assertIs(sweep.build_folder_size(closed), sweep.UnknownSize.NOT_MEASURED)
        # A part that disappears during the walk leaves the other parts measured. An absent folder has size 0.
        part.chmod(0o755)
        kept = closed / "kept"
        _ = kept.write_text(CANARY)
        scan = os.scandir

        def lose_part(path: str) -> Iterator[os.DirEntry[str]]:
            if path == str(part):
                (part / "output.d").unlink()
                part.rmdir()
            return scan(path)

        with mock.patch.object(os, "scandir", lose_part):
            self.assertEqual(sweep.build_folder_size(closed), kept.stat().st_blocks * 512)
        self.assertFalse(part.exists())
        self.assertEqual(sweep.build_folder_size(part), 0)

    def test_remove_mode_keeps_a_worktree_whose_lock_is_taken_after_the_check(self) -> None:
        landed = self.workspace / "proof/unit/landed"
        check = finished_worktrees.assess_unit_worktrees
        with ExitStack() as held:
            lock = held.enter_context(landed.with_name("landed.lock").open("a"))
            checks: list[tuple[Path, ...] | None] = []

            def check_then_take_lock(source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                                     paths: tuple[Path, ...] | None = None,
                                     keep_unfinished_work: finished_worktrees.UnfinishedWorkCheck,
                                     ) -> tuple[finished_worktrees.FinishedWorktree | finished_worktrees.KeptWorktree
                                                | finished_worktrees.SkippedWorktree, ...]:
                # A process takes the checkout lock after the last check, inside finish, and before the removal.
                found = check(source, unit_folder, unit, snapshot, paths=paths, keep_unfinished_work=keep_unfinished_work)
                checks.append(paths)
                if checks.count((landed,)) == 2:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return found

            _ = held.enter_context(mock.patch.object(finished_worktrees, "assess_unit_worktrees",
                                                     check_then_take_lock))
            output = self.sweep("remove")

        self.assertIn(f"kept {str(landed)!r}: {finished_worktrees.WorktreeKeepReason.LOCK_HELD.value}\n", output)
        self.assertTrue(landed.is_dir())

    def test_the_removal_lock_exists_for_a_checkout_that_had_no_lock_file(self) -> None:
        checkout = self.workspace / "proof/unit/unlocked"
        checkout.mkdir(parents=True)
        lock_path = checkout.with_name("unlocked.lock")
        self.assertFalse(lock_path.exists())
        with finished_worktrees.hold_checkout_lock(checkout), lock_path.open("a") as late:
            # A process that opens the lock after the sweep took it cannot take it.
            with self.assertRaises(BlockingIOError):
                fcntl.flock(late, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def other_run(self) -> Path:
        run = self.base / "other-run"
        phase = run / "phases/edit"
        phase.mkdir(parents=True)
        _ = (phase / "worktree").write_text(str(self.workspace / "proof/unit/landed"))
        record = Path(os.environ["STAFF_FILE"])
        data = cast(dict[str, list[dict[str, object]]], json.loads(record.read_text()))
        data["rows"][0]["run"] = str(run)
        _ = record.write_text(json.dumps(data))
        return run / "progress_history_state.json"

    def test_report_mode_lists_only_a_landed_worktree(self) -> None:
        printed = self.sweep("report")
        units = self.workspace / "proof/unit"
        for name in FINISHED:
            self.assertIn(f"kept for a manual removal list: {units / name} (sweep, finished worktree)", printed)
        for name in KEPT:
            self.assertNotIn(f"{units / name} ", printed)
        for name in (*FINISHED, *KEPT):
            self.assertTrue((units / name / ".git").exists(), name)

        state = self.other_run()
        path = units / "landed"
        busy = f"kept {path}: an open phase or worker task uses the worktree"
        unreadable = f"kept {path}: the phase or worker task records cannot be read"
        listed = f"kept for a manual removal list: {path} (sweep, finished worktree)"
        (state.parent / "phases/invalid/worktree").mkdir(parents=True)
        command = ["assign", "--cwd", str(path)]
        alias = self.base / "alias"
        alias.symlink_to(units)
        move = worktree_records.WorktreeMove(units / "former", path, "proof", "unit", "landed",
                                             worktree_records.MoveOutput.LIVE_UNIT)
        identity = worktree_records.FolderIdentity.read(path)
        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.base / "moves")}):
            worktree_records.write_move(worktree_records.MoveJournal(
                move, identity, identity, "", path / ".git", (), worktree_records.MoveStage.FINISHED))
            _ = state.write_text(json.dumps({"pass": {"impl": {
                "status": "active", "launcher_command": ["assign", "--cwd", str(alias / "former")]}}}))
            with self.subTest(case="moved checkout under an alias"):
                self.assertIn(busy, self.sweep("report"))

        def worker(*args: str) -> str:
            return json.dumps({"pass": {"builder": {"status": "active", "launcher_command": args}}})

        for case, contents, expected in (
            ("invalid names", '{"open_phases":[{"id":"edit"}],"work_names":[]}', unreadable),
            ("empty name", '{"open_phases":[{"id":"edit"}],"work_names":{"edit":""}}', unreadable),
            ("worker missing command", '{"pass":{"builder":{"status":"active"}}}', unreadable),
            ("worker empty command", worker(), unreadable),
            ("worker no cwd", worker("assign"), unreadable),
            ("worker relative", worker("assign", "--cwd", "landed"), unreadable),
            ("worker home", worker("assign", "--cwd=~/worktrees/proof/unit/landed"), busy),
            ("open phase", '{"open_phases":[{"id":"edit"}]}', busy),
            ("worker", json.dumps({"pass": {"impl": {"status": "active", "launcher_command": command}}}), busy),
            ("subfolder", json.dumps({"pass": {"impl": {
                "status": "active", "launcher_command": ["assign", f"--cwd={path}/src"]}}}), busy),
            ("closed", json.dumps({"open_phases": [], "pass": {"impl": {
                "status": "completed", "launcher_command": command}}}), listed),
            ("broken", "{", unreadable),
            ("wrong shape", '{"open_phases":{}}', unreadable),
            ("missing phase", '{"open_phases":[{"id":"missing"}]}',
             f"kept {path}: open phase missing of proof names no worktree"),
            ("invalid checkout", '{"open_phases":[{"id":"invalid"}]}', unreadable),
        ):
            with self.subTest(case=case):
                _ = state.write_text(contents)
                printed = self.sweep("report")
                self.assertIn(expected, printed)
                if expected == unreadable:
                    diagnostic = f"cannot read the phase and worker task records of {state.parent}: "
                    self.assertEqual(printed.count(diagnostic), 1)
                    self.assertTrue(printed.partition(diagnostic)[2].splitlines()[0].strip())
                    if case.startswith("worker"):
                        self.assertIn("builder", printed.partition(diagnostic)[2].splitlines()[0])
                if expected != listed:
                    self.assertNotIn(listed, printed)

        record = Path(os.environ["STAFF_FILE"])
        rows = cast(dict[str, list[dict[str, object]]], json.loads(record.read_text()))["rows"]
        run = rows[0].pop("run")
        _ = state.write_text('{"open_phases":[{"id":"edit"}]}')
        producer = {"id": str(uuid4()), "kind": "producer", "name": "retired", "parent": None,
                    "retired_producer": "old", "run": run}
        unit = self.base / "unit"
        unit.mkdir()
        _ = (unit / state.name).write_text(state.read_text())
        missing = self.base / "missing"
        for case, fields, expected in (
            ("incomplete", {"rows": rows, "completeness": "incomplete"}, unreadable),
            ("retained producer", {"rows": [*rows, producer]}, busy),
            ("unknown session root", {"rows": [*rows, {**producer, "run": str(unit)}]}, unreadable),
            ("missing session root", {"rows": [*rows, {**producer, "run": str(missing / "one/unit")}]}, unreadable),
        ):
            root = {session_folder.ROOT_ENV: str(missing)} if case == "missing session root" else {}
            with self.subTest(case=case), mock.patch.dict(os.environ, root):
                _ = record.write_text(json.dumps({"schema": 2, **fields}))
                printed = self.sweep("report")
                self.assertIn(expected, printed)
                self.assertNotIn(listed, printed)
                if case == "incomplete":
                    self.assertEqual(printed.count("the staff record is incomplete"), 1)
                if case.endswith("session root"):
                    self.assertIn("Cannot identify the session root for the unit folder", printed)

    def unit_run(self) -> Path:
        """Give the unit a run with no phase folder, and return its recorder file."""
        run = self.base / "unit-run"
        run.mkdir()
        self.move_run(run, "unit")
        return run / "progress_history_state.json"

    def move_run(self, run: Path, owner: str) -> None:
        """Give the run to one staff member. A second unit and a worker of the unit are in the record too."""
        record = Path(os.environ["STAFF_FILE"])
        rows = cast(dict[str, list[dict[str, object]]], json.loads(record.read_text()))["rows"][:2]
        rows.append({"id": str(uuid4()), "parent": rows[0]["id"], "kind": "unit", "name": "other", "unit_type": "direct"})
        rows.append({"id": str(uuid4()), "parent": rows[1]["id"], "kind": "worker", "name": "impl"})
        for row in rows:
            _ = row.pop("run", None)
            if row["name"] == owner:
                row["run"] = str(run)
        _ = record.write_text(json.dumps({"schema": 2, "rows": rows}))

    def test_an_open_phase_that_names_no_worktree_keeps_each_worktree_that_it_can_use(self) -> None:
        state = self.unit_run()
        run = state.parent
        landed = self.workspace / "proof/unit/landed"
        listed = f"kept for a manual removal list: {landed} (sweep, finished worktree)"

        def check(owner: str, *phases: str) -> None:
            """Without an owner, the worktree goes on the list."""
            _ = state.write_text(json.dumps({"open_phases": [{"id": phase} for phase in phases]}))
            printed = self.sweep("report")
            self.assertEqual(f"kept {landed}: open phase l6307 of {owner} names no worktree\n" in printed, bool(owner), printed)
            self.assertEqual(listed in printed, not owner, printed)
            self.assertIn(f"kept {landed.with_name('home')}: the worktree is a unit home\n", printed)

        with self.subTest(case="no phase folder"):
            check("unit", "l6307")
        with self.subTest(case="no open phase"):
            check("")
        # The unit "other" has the same showrunner, and "proof" is that showrunner.
        for run_owner, owner in (("other", ""), ("proof", "proof"), ("impl", "unit")):
            with self.subTest(run_owner=run_owner):
                self.move_run(run, run_owner)
                check(owner, "l6307")
        self.move_run(run, "unit")
        (run / "phases/l6307").mkdir(parents=True)
        with self.subTest(case="phase folder without the file"):
            check("unit", "l6307")
        baseline = run / "phases/l6307/phase_baseline"
        _ = baseline.write_text("")
        with self.subTest(case="empty baseline"):
            check("unit", "l6307")
        _ = baseline.write_text(f"{'0' * 40}\n")
        with self.subTest(case="claim in the home worktree"):
            check("", "l6307")
        with self.subTest(case="a second phase without a record"):
            _ = state.write_text('{"open_phases":[{"id":"l6307"},{"id":"l969"}]}')
            self.assertIn(f"kept {landed}: open phase l969 of unit names no worktree\n", self.sweep("report"))
        _ = (run / "phases/l6307/worktree").write_text(str(landed))
        with self.subTest(case="claim in this worktree"):
            _ = state.write_text('{"open_phases":[{"id":"l6307"}]}')
            self.assertIn(f"kept {landed}: an open phase or worker task uses the worktree\n", self.sweep("report"))
        baseline.unlink()
        _ = (run / "phases/l6307/worktree").write_text(str(landed.with_name("home")))
        with self.subTest(case="checkout file of another worktree"):
            check("", "l6307")

    def test_work_of_a_staff_member_covers_the_units_below_it(self) -> None:
        with isolated_staff_file(self.base / "deep-staff.json", {}):
            producer = fixture_member("producer", name="bob")
            upper = fixture_member("showrunner", name="upper")
            _ = fixture_member("unit", name="aside", parent=fixture_member("showrunner", name="beside").id)
            lower = fixture_member("showrunner", name="lower", parent=upper.id)
            near = fixture_member("unit", name="near", parent=upper.id)
            deep = fixture_member("unit", name="deep", parent=lower.id)
            snapshot = staff.snapshot()
            # No staff row names the producer of a showrunner, so work of a producer can use each worktree.
            every = {"near", "deep", "aside"}
            for owner, units in ((producer, every), (upper, {"near", "deep"}), (lower, {"deep"}),
                                 (near, {"near"}), (deep, {"deep"}), (None, every)):
                with self.subTest(owner=owner.name if owner is not None else "unknown"):
                    self.assertEqual(finished_worktrees.units_below(owner, snapshot), units)

    def test_a_phase_that_opens_after_the_list_keeps_the_worktree(self) -> None:
        state = self.unit_run()
        landed = self.workspace / "proof/unit/landed"
        listed = sweep.finished_worktree_rows
        hold = finished_worktrees.hold_checkout_lock

        def open_phase() -> None:
            _ = state.write_text('{"open_phases":[{"id":"l6307"}]}')

        def list_then_open(
                plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS) -> list[sweep.FinishedWorktree]:
            rows = listed(plan, scope=scope)
            open_phase()
            return rows

        def open_then_hold(path: Path) -> AbstractContextManager[None]:
            open_phase()
            return hold(path)

        for target, name, replacement, reason in (
            (sweep, "finished_worktree_rows", list_then_open,
             "it is no longer a finished worktree (open phase l6307 of unit names no worktree)"),
            (finished_worktrees, "hold_checkout_lock", open_then_hold,
             "open phase l6307 of unit names no worktree"),
        ):
            _ = state.write_text("{}")
            with self.subTest(name=name), mock.patch.object(target, name, replacement):
                printed = self.sweep("remove")
                self.assertIn(f"kept {str(landed)!r}: {reason}\n", printed)
                self.assertTrue((landed / ".git").exists())

    def test_remove_mode_keeps_finished_worktrees_without_proof(self) -> None:
        record = sweep.FINISHED_WORKTREE_RULE.path()
        record.unlink()
        for state in ("missing", "invalid"):
            if state == "invalid":
                _ = record.write_text("{}")
            with self.subTest(state=state), mock.patch.object(worktrees, "git", wraps=worktrees.git) as git:
                printed = self.sweep("remove")
                self.assertIn("wait for the finished-worktree proof record", printed)
                self.assertFalse(any(call.args[1:3] == ("worktree", "remove") for call in git.call_args_list))
                for name in FINISHED:
                    self.assertTrue((self.workspace / "proof/unit" / name / ".git").exists())

    def test_finished_worktree_proof_requires_three_lists_with_finished_worktrees(self) -> None:
        self.check_proof_command(removal_approval.RemovalKind.FINISHED_WORKTREE)

    def test_the_proof_of_equal_changes_requires_three_lists_with_such_worktrees(self) -> None:
        _ = self.pick_landed()
        self.check_proof_command(removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL)

    def check_proof_command(self, kind: removal_approval.RemovalKind) -> None:
        rule = sweep.FINISHED_WORKTREE_RULES[kind]
        record = self.base / f"sweep/{kind.value}-removal-proof.json"
        record.unlink()
        self.assertEqual(sweep.proof_state(kind), (str(record), False))
        lists: list[str] = []
        for _index in range(3):
            _ = self.sweep("report")
            report = sweep.newest_report()
            assert report is not None
            lists.append(str(report))
        other = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        _ = other.add_manual(removal_guard.Tool.BUILD, self.base / "other", self.base, 1, sweep.IDLE_REASON)
        with redirect_stderr(errors := io.StringIO()):
            self.assertEqual(sweep.prove_main([kind.value, *lists[:2], str(other.publish())]), 1)
        self.assertIn(f"it holds no {kind.value} row", errors.getvalue())
        self.assertFalse(record.exists())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.prove_main([kind.value, *lists]), 0)
        self.assertTrue(rule.proved())
        if sys.platform == "linux":
            with redirect_stdout(printed := io.StringIO()):
                self.assertEqual(sweep.first_run_main([kind.value]), 0)
            self.assertIn(f"proof record: {record} (proved)", printed.getvalue())
        self.assertEqual(sweep.proof_state(kind), (str(record), True))
        self.assertEqual(json.loads(record.read_text()), {"removal_lists": sorted(Path(name).name for name in lists)})

    def test_remove_mode_keeps_the_checkout_when_release_fails(self) -> None:
        from scripts.direct.test_phase_reservation import busy_checkout_ledger

        tree = self.workspace / "proof/unit/landed"
        path = busy_checkout_ledger(self.base, tree, dict(os.environ))
        with mock.patch.dict(os.environ, {"PATH": path}):
            printed = self.sweep("remove")
        self.assertIn(f"kept {str(tree)!r}: reservation fixture-claim: fixture ledger busy", printed)
        self.git(tree, "rev-parse", "--verify", "HEAD")

    def test_remove_mode_removes_only_the_finished_worktree_and_records_it(self) -> None:
        units = self.workspace / "proof/unit"
        for name in (*FINISHED, *KEPT):
            with build_folders.folder_removal_lease(units / name, create=True):
                _ = build_folders.lease_path(units / name).write_text('{"released": true}\n')
        printed = self.sweep("remove")
        for name in FINISHED:
            self.assertIn(f"removed worktree {str(units / name)!r}", printed)
            self.assertEqual(list(units.glob(f"{name}*")), [])
        for name in KEPT:
            self.assertTrue((units / name / ".git").exists(), name)
            self.assertTrue(units.joinpath(f"{name}.lock").is_file(), name)
            self.assertTrue(build_folders.lease_path(units / name).is_file(), name)
        self.assertEqual((units / "changed/new.txt").read_text(), CANARY)
        records = "".join(path.read_text() for path in (self.base / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)

    def ignore(self, *patterns: str) -> Path:
        exclude = self.source / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a", encoding="utf-8") as output:
            _ = output.write("".join(f"{pattern}\n" for pattern in patterns))
        return self.workspace / "proof/unit/landed"

    def test_remove_mode_keeps_a_worktree_with_an_ignored_file_that_no_tool_makes_again(self) -> None:
        landed = self.ignore("handoff.md")
        _ = (landed / "handoff.md").write_text(CANARY)
        printed = self.sweep("remove")
        self.assertNotIn(f"removed worktree {str(landed)!r}", printed)
        self.assertNotIn(f"{landed} (sweep, finished worktree)", printed)
        self.assertEqual((landed / "handoff.md").read_text(), CANARY)
        self.assertEqual(worktrees.ignored_files_check(landed),
                         worktrees.Kept(landed, "ignored files that only the worktree holds: handoff.md"))

    def copy_settings_template(self) -> Path:
        """Give the landed worktree a copy of the settings template in ~/.claude."""
        landed = self.workspace / "proof/unit/landed"
        _ = copy_settings_template(self.base / ".claude", landed, self.git)
        return landed

    def test_a_settings_file_keeps_the_worktree_when_the_template_history_is_not_complete(self) -> None:
        landed = self.copy_settings_template()
        claude = self.base / ".claude"
        head = (claude / ".git/refs/heads/main").read_text()
        kept = finished_worktrees.UncommittedWork(
            landed, f"ignored files that only the worktree holds: {settings_template.SETTINGS_FILE}")
        self.assertIsNone(finished_worktrees.ignored_work(landed))
        for name, content in (("HEAD", "ref: refs/heads/absent\n"), ("shallow", head)):
            with self.subTest(name=name):
                settings_template.template_versions.cache_clear()
                _ = (claude / ".git" / name).write_text(content)
                self.assertEqual(finished_worktrees.ignored_work(landed), kept)
                self.assertIsInstance(settings_template.template_versions(claude),
                                      settings_template.TemplateHistoryUnreadable)
                _ = (claude / ".git/HEAD").write_text("ref: refs/heads/main\n")

    def test_a_linked_settings_folder_with_a_template_copy_gives_no_template_copy(self) -> None:
        landed = self.copy_settings_template()
        self.assertEqual(settings_template.template_copies(landed), (settings_template.SETTINGS_FILE,))
        folder = (landed / ".claude").rename(self.base / "folder")
        (landed / ".claude").symlink_to(folder, target_is_directory=True)
        self.assertEqual(settings_template.template_copies(landed), ())

    def test_a_copy_of_the_settings_template_is_finished_for_the_sweep_and_not_for_make(self) -> None:
        landed = self.copy_settings_template()
        scan = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.base),))
        for work, finished in ((finished_worktrees.OpenWork(frozenset()), (landed,)),
                               (finished_worktrees.SKIP_OPEN_WORK, ())):
            with self.subTest(work=work):
                self.assertEqual(finished_worktrees.finished_unit_worktrees(
                    self.source, landed.parent, "unit", staff.snapshot(), read_directories=lambda: scan,
                    paths=(landed,), keep_unfinished_work=work), finished)

    def test_a_worktree_with_equal_changes_is_finished_for_the_sweep_and_not_for_make(self) -> None:
        landed = self.pick_landed()
        scan = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.base),))
        for work, finished in ((finished_worktrees.OpenWork(frozenset()), (landed,)),
                               (finished_worktrees.SKIP_OPEN_WORK, ())):
            with self.subTest(work=work):
                self.assertEqual(finished_worktrees.finished_unit_worktrees(
                    self.source, landed.parent, "unit", staff.snapshot(), read_directories=lambda: scan,
                    paths=(landed,), keep_unfinished_work=work), finished)

    def test_remove_mode_removes_a_worktree_with_only_regenerated_ignored_files(self) -> None:
        landed = self.ignore("__pycache__/", ".pytest_cache/", ".direnv/", "/target")
        for folder in ("scripts/__pycache__", ".pytest_cache", ".direnv"):
            (landed / folder).mkdir(parents=True)
            _ = (landed / folder / "cache").write_text("cache")
        (landed / "target").symlink_to(self.base / "output")
        self.assertIsInstance(worktrees.ignored_files_check(landed), worktrees.Clean)
        printed = self.sweep("remove")
        self.assertIn(f"removed worktree {str(landed)!r}", printed)
        self.assertFalse(landed.exists())

    def test_remove_mode_keeps_a_worktree_that_became_a_unit_home_after_the_list(self) -> None:
        units = self.workspace / "proof/unit"
        listed = sweep.finished_worktree_rows
        state = self.other_run()
        record = Path(os.environ["STAFF_FILE"])
        original = record.read_text()

        def list_then_move_home(
                plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS) -> list[sweep.FinishedWorktree]:
            rows = listed(plan, scope=scope)
            if adoption == "phase":
                _ = state.write_text('{"open_phases":[{"id":"edit"}]}')
            else:
                _ = record.write_text(original.replace(str(units / "home"), str(units / "landed")))
            return rows

        for adoption in ("home", "phase"):
            with self.subTest(adoption=adoption), mock.patch.object(sweep, "finished_worktree_rows", list_then_move_home):
                printed = self.sweep("remove")
                self.assertIn(f"kept {str(units / 'landed')!r}: it is no longer a finished worktree", printed)
                self.assertTrue((units / "landed/.git").exists())
                if adoption == "phase":
                    self.assertNotIn("cannot read the phase and worker task records", printed)
                    self.assertIn("an open phase or worker task uses the worktree", printed)
            _ = record.write_text(original)

        _ = state.write_text("{}")
        hold = finished_worktrees.hold_checkout_lock

        def start_worker_before_lock(path: Path) -> AbstractContextManager[None]:
            _ = state.write_text(json.dumps({"pass": {"impl": {
                "status": "active", "launcher_command": ["assign", "--cwd", str(path)]}}}))
            return hold(path)

        with (self.subTest(adoption="worker before lock"),
              mock.patch.object(finished_worktrees, "hold_checkout_lock", start_worker_before_lock),
              mock.patch.object(worktrees, "git", wraps=worktrees.git) as git):
            printed = self.sweep("remove")
            self.assertFalse(any(call.args[1:3] == ("worktree", "remove") for call in git.call_args_list))
            self.assertIn(f"kept {str(units / 'landed')!r}: an open phase or worker task uses the worktree", printed)

    def test_checkout_adoption_after_the_final_read_conflicts_with_removal(self) -> None:
        from scripts.worktree import worktrees

        path = self.workspace / "proof/unit/landed"
        row = next(row for row in staff.snapshot().rows if row.kind == "unit")
        git = worktrees.git
        observed = False

        def adopt() -> None:
            _ = staff.set_worktree(row.id, staff.PresentWorktree(local_machine(), path), expected=row.worktree)

        with (ThreadPoolExecutor(1) as tasks,
              mock.patch.object(folder_publication, "probe_timing", return_value=build_folder_lock.NO_WAIT)):
            def call_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
                nonlocal observed
                if args == ("worktree", "remove", str(path)):
                    with self.assertRaises(build_folders.PublicationNameHeld):
                        tasks.submit(adopt).result(timeout=5)
                    observed = True
                return git(repo, *args, check=check)

            with mock.patch.object(worktrees, "git", side_effect=call_git):
                printed = self.sweep("remove")
        self.assertTrue(observed, printed)
        self.assertFalse(path.exists())


    def test_repository_sweep_keeps_a_home_recorded_through_a_symlink_in_remove_mode(self) -> None:
        unit = self.workspace / "proof/unit"
        self.git(unit / "synced", "commit", "-q", "--allow-empty", "-m", "Land the second worktree")
        self.git(unit / "synced", "push", "-q", "origin", "HEAD:main")
        alias = self.base / "unit-alias"
        alias.symlink_to(unit, target_is_directory=True)
        staff_file = Path(os.environ["STAFF_FILE"])
        _ = staff_file.write_text(staff_file.read_text().replace(str(unit / "home"), str(alias / "landed")))
        _ = write_config_fixture(self.config, "".join((
            f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n", "removal.mode=remove\n")))
        scan = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.base),))
        with (mock.patch.object(checkout_safety, "linux_process_directories", return_value=scan),
              mock.patch.object(checkout_safety, "mac_process_directories", return_value=scan),
              mock.patch.object(sweep, "send_sweep_keep"), redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(sweep.main(["--unused-folders", "--repo", str(self.source)]),
                             0, printed.getvalue())
        self.assertTrue((unit / "landed/.git").exists(), printed.getvalue())
        self.assertFalse((unit / "synced").exists(), printed.getvalue())


class FinishedNumberedCopyTests(unittest.TestCase):
    # The bubblewrap test clears this flag, so its inner run uses the real process check.
    fixed_process_check: ClassVar[bool] = True
    root: Path = Path()
    source: Path = Path()
    settings: Path = Path()
    commit: str = ""
    now: float = 0

    @override
    def setUp(self) -> None:
        _ = self.enterContext(mock.patch.object(sweep, "mac_sweep_proved", return_value=True))
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_fault", return_value=""))
        _ = self.enterContext(proved_build_output())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-copies-"))).resolve()
        configuration = private_copy_config(self.root)
        self.settings = configuration.settings
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **configuration.environment,
            "HOME": str(self.root),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "BUILD_HOLD_DIR": str(self.root / "holders"),
        })))
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        _ = self.enterContext(isolated_staff_file(staff_file, {}))
        if self.fixed_process_check:
            _ = self.enterContext(mock.patch.object(
                tmp_sweep, "removal_process_paths", return_value=tmp_sweep.ProcessUsesKnown([])))
            _ = self.enterContext(mock.patch.object(checkout_safety, "process_directories",
                                                    return_value=checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, self.root),))))
        _ = self.enterContext(private_mac_process_reads())
        self.source = self.root / "proof"
        self.source.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(self.source)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(self.source), "remote", "add", "origin",
                            "git@example.invalid:group/proof.git"], check=True, timeout=30)
        _ = (self.source / "source.txt").write_text(CANARY)
        self.commit = commit_repository(self.source, "Create the fixture")
        _ = subprocess.run(["git", "-C", str(self.source), "update-ref", "refs/remotes/origin/main", self.commit],
                           check=True, timeout=30)
        self.now = time.time()

    def idle_copy(self, number: int) -> Path:
        with build_copies.take_copy(self.source, self.commit, showrunner="proof", unit="unit",
                                    work="sweep", purpose="test",
                                    selection=build_copies.ExactCopyRequest(number)) as copy:
            path = copy.path
        old = self.now - 10 * sweep.DAY_SECONDS
        os.utime(path / build_folders.COPY_USE_STAMP, (old, old))
        self.age_copy_target(path)
        return path

    def age_copy_target(self, path: Path) -> None:
        target = path / "target"
        old = self.now - 10 * sweep.DAY_SECONDS
        for entry in (target, *target.iterdir()):
            os.utime(entry, (old, old), follow_symlinks=False)

    def test_copy_age_includes_only_target_and_its_direct_entries_beside_the_stamp(self) -> None:
        cases = (("old target", True), ("new test-runs", False), ("new target", False),
                 ("new index", True), ("absent target", True), ("target link", False))
        for number, (case, expired) in enumerate(cases, 1):
            with self.subTest(case=case):
                path = self.idle_copy(number)
                target = path / "target"
                if case in ("absent target", "target link"):
                    target.rmdir()
                if case == "target link":
                    target.symlink_to(path / "missing")
                elif case != "absent target":
                    runs = target / "test-runs"
                    runs.mkdir(parents=True)
                    _ = (runs / "recent").write_text(CANARY)
                    self.age_copy_target(path)
                    if case == "new test-runs":
                        _ = (runs / "another").write_text(CANARY)
                    elif case == "new target":
                        os.utime(target)
                    elif case == "new index":
                        directory = worktree_records.git(path, "rev-parse", "--absolute-git-dir").stdout.strip()
                        os.utime(Path(directory) / "index")
                old = build_folders.folders_with_old_use((path,), cutoff=self.now - 2 * sweep.DAY_SECONDS)
                self.assertEqual(old, (path,) if expired else ())

    def test_listing_an_idle_copy_preserves_the_git_index(self) -> None:
        path = self.idle_copy(1)
        index = Path(worktree_records.git(path, "rev-parse", "--absolute-git-dir").stdout.strip()) / "index"
        old = self.now - 10 * sweep.DAY_SECONDS
        os.utime(path / "source.txt", (old, old))
        os.utime(index, (old, old))
        before = index.read_bytes(), index.stat().st_mtime_ns
        status, printed = self.run_sweep("report")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        _ = subprocess.run(["git", "status"], cwd=path, env=fixture_git_environment(self.root),
                           capture_output=True, timeout=30, check=True)
        self.assertNotEqual(index.read_bytes(), before[0])
        self.assertGreater(index.stat().st_mtime_ns, before[1])

    def run_sweep(self, mode: str, *, dry_run: bool = False) -> tuple[int, str]:
        _ = write_config_fixture(self.settings, f"removal.mode={mode}\n")
        with redirect_stdout(io.StringIO()) as output:
            status = sweep.sweep_unused_folders(dry_run, now=self.now, lint_settings=conf.read("lint"))
        return status, output.getvalue()

    def records(self) -> str:
        return "".join(path.read_text() for path in (self.root / "buildlog").rglob("*.jsonl"))

    @unittest.skipUnless(sys.platform == "linux", "the lists of this kind are on natedev")
    def test_an_idle_copy_goes_only_with_the_proof_of_three_lists(self) -> None:
        path, rule = self.idle_copy(1), sweep.IDLE_COPY_RULE
        with mock.patch.object(sweep, "IDLE_COPY_RULE",
                               removal_proof.RemovalProof(rule.rule, rule.record, rule.reasons)):
            _, printed = self.run_sweep("remove")
            self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
            self.assertTrue(path.is_dir())
            lists: list[str] = []
            for _index in range(removal_proof.PROOF_RUNS):
                _ = self.run_sweep("report")
                report = sweep.newest_report()
                assert report is not None
                lists.append(str(report))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(sweep.prove_main(["idle-copy", *lists]), 0)
            _, printed = self.run_sweep("remove")
            self.assertFalse(path.exists(), printed)

    def test_adoption_during_child_lease_scan_keeps_copy(self) -> None:
        path = self.idle_copy(1)
        scan = build_folders.hold_child_leases
        location = staff.PresentWorktree(local_machine(), path)
        row = fixture_member("producer", name="adopter")

        def adopt() -> staff.StaffRow:
            return staff.set_worktree(row.id, location, expected=row.worktree)

        _ = write_config_fixture(self.settings, "removal.mode=remove\n")
        with (ThreadPoolExecutor(1) as tasks,
              mock.patch.object(folder_publication, "probe_timing", return_value=build_folder_lock.NO_WAIT)):
            def adopt_after_scan(*args: object, **kwargs: object) -> build_folders.RemovalLockHeld:
                _ = cast(Callable[..., object], scan)(*args, **kwargs)
                with self.assertRaises(build_folders.PublicationNameHeld):
                    _ = tasks.submit(adopt).result(timeout=5)
                return build_folders.RemovalLockHeld(path / "fixture.lock")

            with (mock.patch.object(build_folders, "hold_child_leases", side_effect=adopt_after_scan),
                  self.assertRaisesRegex(build_copies.BuildFolderInUse, "a lease lock or owner is active")):
                _ = build_copies.remove_numbered_copy(path)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(adopt().worktree, location)
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, finished_output.STAFF_HOME_OUTPUT):
            _ = build_copies.remove_numbered_copy(path)
        self.assertTrue(path.is_dir())

    def test_adoption_after_final_read_waits_for_removal_lease(self) -> None:
        path = self.idle_copy(1)
        row = fixture_member("producer", name="adopter")
        snapshot = staff.authority_snapshot

        def try_to_adopt() -> None:
            _ = staff.set_worktree(row.id, staff.PresentWorktree(local_machine(), path), expected=row.worktree)

        with (ThreadPoolExecutor(1) as tasks,
              mock.patch.object(folder_publication, "probe_timing", return_value=build_folder_lock.NO_WAIT)):
            def read_staff() -> staff.StaffSnapshot:
                current = snapshot()
                with self.assertRaises(build_folders.PublicationNameHeld):
                    tasks.submit(try_to_adopt).result(timeout=5)
                return current

            _ = write_config_fixture(self.settings, "removal.mode=remove\n")
            with mock.patch.object(staff, "authority_snapshot", side_effect=read_staff) as final_read:
                _ = build_copies.remove_numbered_copy(path)
            final_read.assert_called()
        self.assertEqual(staff.by_id(row.id), row)
        self.assertFalse(path.exists())

    def test_incomplete_authority_keeps_the_saved_copy_and_stage(self) -> None:
        original = self.idle_copy(1)
        path = self.idle_copy(2)
        stage = interrupt_copy_after_staging(path)
        fields = {"schema": 2, "rows": [{"id": str(uuid4()), "kind": "future"}]}
        _ = Path(os.environ["STAFF_FILE"]).write_text(json.dumps(fields))
        self.assertIs(staff.authority_snapshot().completeness, staff.StaffCompleteness.INCOMPLETE)
        _ = write_config_fixture(self.settings, "removal.mode=remove\n")
        for candidate in (original, path):
            with self.subTest(path=candidate):
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "staff authority snapshot is incomplete"):
                    _ = build_copies.remove_numbered_copy(candidate)
        self.assertTrue(original.is_dir())
        self.assertTrue(stage.is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)

    def test_report_lists_an_idle_numbered_copy_without_removing_it(self) -> None:
        path = self.idle_copy(1)
        with mock.patch.object(build_copies, "remove_numbered_copy") as remove:
            status, printed = self.run_sweep("report")
            self.assertEqual(status, 0, printed)
            self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
            lists = list((self.root / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
            self.assertEqual(len(lists), 1)
            row = removal_guard.ListedEntry.parse(lists[0].read_text().strip())
            self.assertEqual((row.path, row.reason, row.fingerprint), (path, "expired build folder", ""))

            status, printed = self.run_sweep("remove", dry_run=True)
            self.assertEqual(status, 0, printed)
            self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
            self.assertFalse(any(line.startswith("removal list: ") for line in printed.splitlines()))
        remove.assert_not_called()
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_a_root_kept_whole_in_two_runs_sends_one_notice_and_a_listing_run_clears_it(self) -> None:
        path = self.idle_copy(1)
        root = build_folders.build_root().resolve()
        marker = self.root / removal_guard.LIST_DIRECTORY / "sweep-keeps" / hashlib.sha256(os.fsencode(root)).hexdigest()
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            with (mock.patch.object(finished_output, "_build_process_scan_failure", return_value="the scan failed"),
                  redirect_stderr(io.StringIO())):
                for count in (0, 1, 1):
                    status, printed = self.run_sweep("report")
                    self.assertEqual(status, 0, printed)
                    self.assertEqual(send.call_count, count)
            send.assert_called_once_with(((root, "the scan failed"),), mock.ANY)
            self.assertTrue(marker.exists())
            status, printed = self.run_sweep("report")
            self.assertEqual(status, 0, printed)
            self.assertEqual(send.call_count, 1)
        self.assertFalse(marker.exists())
        self.assertTrue(path.is_dir())

    def test_report_notices_a_repeated_fixed_folder_refusal_without_removal(self) -> None:
        path = self.idle_copy(1)
        protected = path / "fixed"
        protected.mkdir()
        with (mock.patch.object(build_folders, "hold_child_leases",
                                side_effect=build_folders.FixedBuildFolderRemovalRefused(protected)),
              mock.patch.object(build_copies, "remove_numbered_copy") as remove,
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for count in (0, 1):
                status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertEqual(send.call_count, count)
            remove.assert_not_called()
        self.assertTrue(protected.is_dir())


    def test_report_notices_a_repeated_protected_mount_without_removal(self) -> None:
        path = self.idle_copy(1)
        before = (path / "source.txt").read_bytes(), build_folders.lease_path(path).read_bytes()
        with (mock.patch.object(build_folders, "may_remove_folder_tree", return_value=False) as guard,
              mock.patch.object(build_copies, "remove_numbered_copy") as remove,
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertEqual(send.call_count, expected)
            self.assertEqual(guard.call_count, 2)
        remove.assert_not_called()
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], ((path, f"{path}: the folder or a mount is protected"),))
        self.assertEqual((path / "source.txt").read_bytes(), before[0])
        self.assertEqual(build_folders.lease_path(path).read_bytes(), before[1])
        self.assertNotIn('"copy release"', self.records())

    def test_only_a_removal_searches_for_the_borrowers_of_a_copy(self) -> None:
        path = self.idle_copy(1)
        (path / "objects").mkdir()
        borrower = session_folder.configured_root() / "outside"
        borrower.mkdir(parents=True)
        _ = worktrees.git(borrower, "init", "-q")
        _ = (borrower / ".git/objects/info/alternates").write_text(f"{path / 'objects'}\n")
        _ = write_config_fixture(self.settings, "removal.mode=remove\n")
        failures: list[finished_output.SweepFailure] = []
        with mock.patch.object(scratch, "temporary_repositories", wraps=scratch.temporary_repositories) as search:
            finished_output.assess_finished_numbered_copy(
                finished_output.FinishedNumberedCopy(path), lambda _path, failure: failures.append(failure))
            search.assert_not_called()
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, f"borrowed: {borrower} still uses its git objects"):
                _ = build_copies.remove_numbered_copy(path)
            search.assert_called()
        self.assertEqual(failures, [])
        self.assertTrue(path.is_dir())

    def test_a_repeated_guard_refusal_of_a_retired_copy_sends_one_notice(self) -> None:
        path = self.idle_copy(1)
        os.utime(path / build_folders.COPY_USE_STAMP)
        retired = retired_units.CleanupNames(frozenset({"unit"}), ())
        refusal = removal_guard.Refused(removal_guard.RefusalReason.MOUNT, "fixture")
        guard = mock.Mock(spec=removal_guard.RemovalGuard, names=mock.Mock(fixed_machines=frozenset[str]()),
                          match_planned_path=mock.Mock(return_value=removal_guard.Form.EMPTY_UNIT),
                          check=mock.Mock(side_effect=refusal))
        with (mock.patch.object(retired_units, "free_names", return_value=retired),
              mock.patch.object(sweep.RetiredBuildSweep, "guard", return_value=guard),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertEqual(send.call_count, expected, printed)
        send.assert_called_once_with(((path, str(refusal)),), mock.ANY)

        with self.subTest(recovery="unit name in use"):
            inbox = self.notice_inbox()
            staged = self.idle_copy(2)
            stage = interrupt_copy_after_staging(staged)
            notices = sweep.SweepNotices()
            recovery = sweep.RetiredBuildSweep(build_folders.build_root(), retired.names, notices)
            parent = fixture_member("showrunner", name="studio")
            _ = fixture_member("unit", name=staged.parent.name, parent=parent.id)
            with redirect_stdout(io.StringIO()) as output:
                status = recovery.remove_one(staged, sweep.RetiredBuildStep.COPY, guard)
            self.assertEqual(status, 0, output.getvalue())
            self.assertIn("unit is no longer free", output.getvalue())
            self.assertEqual((stage / "source.txt").read_text(), CANARY)
            notices.publish()
            self.assertIn(f"{staged}: unit is no longer free", inbox.read_text())

    def test_remove_mode_gives_a_removed_copy_no_kept_verdict_and_no_manual_row(self) -> None:
        path = self.idle_copy(1)
        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"listed for removal: {path} (sweep, expired build folder)\n", printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertNotIn(f"kept for a manual removal list: {path}", printed)
        self.assertNotIn(f"kept {str(path)!r}", printed)
        lists = list((self.root / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1)
        self.assertNotIn(str(path), lists[0].read_text())

    def test_a_second_sweep_stops_while_one_runs(self) -> None:
        path = self.idle_copy(1)
        lock_path = tmp_sweep.state_dir() / "unused-folders.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        _ = write_config_fixture(conf.path("lint"), "disk_cleanup.lock_wait_seconds=0\n")
        with lock_path.open("a") as running:
            fcntl.flock(running, fcntl.LOCK_EX)
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertEqual(printed, "lint sweep: another unused-folder sweep runs; this sweep stops\n")
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())
        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertFalse(path.exists())

    def test_a_sweep_after_a_merge_stops_while_one_runs_and_names_the_timer_sweep(self) -> None:
        lock_path = tmp_sweep.state_dir() / "unused-folders.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        scope = finished_output.MergedWorktreeSweep.__new__(finished_output.MergedWorktreeSweep)
        with lock_path.open("a") as running, redirect_stdout(io.StringIO()) as printed:
            fcntl.flock(running, fcntl.LOCK_EX)
            status = sweep.sweep_unused_folders(False, now=self.now, lint_settings=conf.read("lint"), scope=scope)
        self.assertEqual(status, 0)
        self.assertEqual(printed.getvalue(), "lint sweep: another unused-folder sweep runs; this sweep stops; "
                                             + "the next timer sweep ends the merged worktrees\n")

    def test_a_whole_disk_sweep_waits_for_a_running_sweep_and_then_runs(self) -> None:
        path = self.idle_copy(1)
        lock_path = tmp_sweep.state_dir() / "unused-folders.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        running = lock_path.open("a")
        fcntl.flock(running, fcntl.LOCK_EX)
        waits: list[float] = []

        def end_the_running_sweep(seconds: float) -> None:
            waits.append(seconds)
            running.close()

        _ = write_config_fixture(conf.path("lint"), "disk_cleanup.lock_wait_seconds=11\ndisk_cleanup.lock_retry_seconds=3\n")
        with mock.patch.object(time, "sleep", side_effect=end_the_running_sweep):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertEqual(waits[0], 3)
        self.assertIn("lint sweep: another unused-folder sweep runs; this sweep waits for it\n", printed)
        self.assertNotIn("this sweep stops", printed)
        self.assertFalse(path.exists())
    def test_remove_mode_removes_an_idle_numbered_copy_and_records_it(self) -> None:
        path = self.idle_copy(1)
        (path / "target").mkdir(exist_ok=True)
        _ = (path / "target/CACHEDIR.TAG").write_text(CANARY)
        self.age_copy_target(path)
        with mock.patch.object(build_copies, "remove_numbered_copy", wraps=build_copies.remove_numbered_copy) as remove:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        unused_days = conf.read_or_repository("build_folders").whole("folders.unused_days")
        remove.assert_called_once_with(path, unused_before=self.now - unused_days * sweep.DAY_SECONDS,
                                       check_checkout=mock.ANY, caller_records=True)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        for removed in (path, path.with_suffix(".lock"), build_folders.lease_path(path)):
            self.assertFalse(os.path.lexists(removed), removed)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)

    def test_expired_copy_with_uncommitted_work_stays(self) -> None:
        cases = ("tracked", "untracked", "ignored", "--assume-unchanged", "--skip-worktree",
                 "MERGE_AUTOSTASH", "rebase-merge/autostash", "rebase-apply/autostash")
        for number, case in enumerate(cases, 1):
            with self.subTest(case=case):
                git = worktree_records.git
                if case in ("tracked", "untracked", "ignored"):
                    path, head = self.unpublished_copy(number)
                    _ = git(self.source, "branch", case, head)
                else:
                    path = self.idle_copy(number)
                name = f"{case}.txt" if case in ("untracked", "ignored") else "source.txt"
                if case == "ignored":
                    _ = (self.source / ".git/info/exclude").write_text("ignored.txt\n")
                if case.startswith("--"):
                    _ = git(path, "update-index", case, name)
                _ = (path / name).write_text("unsaved work\n")
                autostash = case.endswith(("AUTOSTASH", "/autostash"))
                marker = Path(git(path, "rev-parse", "--absolute-git-dir").stdout.strip()) / case
                if autostash:
                    stash = git(path, "stash", "create", environment=fixture_git_environment(self.root)).stdout.strip()
                    _ = git(path, "restore", "--", name)
                    marker.parent.mkdir(exist_ok=True)
                    _ = marker.write_text(stash + "\n")
                if case not in ("tracked", "untracked"):
                    self.assertEqual(git(path, "status", "--porcelain", "--untracked-files=no").stdout, "")
                with mock.patch.object(sweep, "send_sweep_keep") as send:
                    status, printed = self.run_sweep("remove")
                self.assertEqual(status, 0, printed)
                reason = ("the worktree has ignored files that no build or tool makes again" if case == "ignored"
                          else "the worktree has tracked or untracked changes")
                self.assertIn(f"kept {str(path)!r}: {reason}", printed)
                self.assertNotIn(f"listed for removal: {path}", printed)
                if autostash:
                    _ = git(path, "stash", "apply", marker.read_text().strip())
                self.assertEqual((path / name).read_text(), "unsaved work\n")
                send.assert_called_once_with(((path, reason),), mock.ANY)
        self.assertNotIn('"copy release"', self.records())

    def test_numbered_copy_with_an_ignored_file_named_target_stays(self) -> None:
        path = self.idle_copy(1)
        _ = (self.source / ".git/info/exclude").write_text("/target\n")
        target = path / "target"
        target.rmdir()
        _ = target.write_text(CANARY)
        with self.assertRaisesRegex(finished_output.CopyCheckoutKept, "cannot read the output: .*target"):
            _ = finished_output.check_numbered_checkout(path, path, lambda _, reason: self.fail(reason.value),
                                                       delete_started=False)

    def test_expired_copy_with_a_lint_copy_stays(self) -> None:
        listed, late, nested = self.idle_copy(1), self.idle_copy(2), self.idle_copy(3)
        # Git status shows no empty folder.
        lint_copy = "target/package/verify-lint-copy"
        nested_copy = "target/alt/target/package/verify-lint-copy"
        (listed / lint_copy).mkdir(parents=True)
        (nested / nested_copy).mkdir(parents=True)
        self.age_copy_target(listed)
        self.age_copy_target(nested)
        claim = build_copies.claim_unused_build_folder

        def add_lint_copy(candidate: Path) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            (candidate / lint_copy).mkdir(parents=True, exist_ok=True)
            self.age_copy_target(candidate)
            return claim(candidate)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=add_lint_copy):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertNotIn(f"listed for removal: {listed}", printed)
        self.assertNotIn(f"listed for removal: {nested}", printed)
        self.assertIn(f"listed for removal: {late}", printed)
        for path, copy in ((listed, lint_copy), (late, lint_copy), (nested, nested_copy)):
            self.assertIn(f"kept {str(path)!r}: {finished_output.LINT_COPY_REASON}\n", printed)
            self.assertTrue((path / copy).is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_expired_copy_with_commits_outside_main_stays(self) -> None:
        refs = ("", "refs/mac-linux/run/target", "refs/cloud-gates/run", "refs/build-copies/take-1",
                "refs/main-sync/run", "refs/future-tool/run")
        for number, ref in enumerate(refs, 1):
            with self.subTest(ref=ref):
                path, head = self.unpublished_copy(number)
                if ref:
                    _ = worktree_records.git(self.source, "update-ref", ref, head)
                with mock.patch.object(sweep, "send_sweep_keep") as send:
                    status, printed = self.run_sweep("remove")
                self.assertEqual(status, 0, printed)
                reason = finished_worktrees.WorktreeKeepReason.OWN_COMMITS.value
                self.assertIn(f"kept {str(path)!r}: {reason}: {head[:12]}; owner: unit; ", printed)
                send.assert_called_once_with(((path, reason),), mock.ANY)
                self.assertEqual(worktrees.git(path, "rev-parse", "HEAD").stdout.strip(), head)
                self.assertEqual(worktrees.git(self.source, "for-each-ref", "refs/rescue").stdout, "")
        self.assertNotIn('"copy release"', self.records())

    def test_expired_copy_whose_checkout_alone_names_a_commit_stays(self) -> None:
        path = self.idle_copy(1)
        git = worktree_records.git
        commit = git(self.source, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Made elsewhere",
                     environment=fixture_git_environment(self.root)).stdout.strip()
        for revision in (commit, self.commit):
            _ = git(path, "checkout", "--detach", revision)
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        reason = finished_worktrees.WorktreeKeepReason.OWN_COMMITS.value
        self.assertIn(f"kept {str(path)!r}: {reason}: {commit[:12]}; owner: unit; ", printed)
        send.assert_called_once_with(((path, reason),), mock.ANY)
        self.assertTrue(path.is_dir())

    def test_expired_copy_whose_reflog_alone_names_a_commit_stays(self) -> None:
        path, commit = self.unpublished_copy(1)
        _ = (self.source / "source.txt").write_text("branch work")
        head = commit_repository(self.source, "Save other work on a branch")
        self.assertEqual(worktrees.git(path, "checkout", "--detach", head).returncode, 0)
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        reason = finished_worktrees.WorktreeKeepReason.OWN_COMMITS.value
        self.assertIn(f"kept {str(path)!r}: {reason}: {commit[:12]}; owner: unit; ", printed)
        send.assert_called_once_with(((path, reason),), mock.ANY)
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())
        _ = worktrees.git(self.source, "branch", "saved", commit)
        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertNotIn(f"kept {str(path)!r}", printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)

    def test_expired_copy_with_a_shared_commit_goes(self) -> None:
        cases = (("HEAD", "refs/heads/local"), ("HEAD", "refs/remotes/origin/topic"),
                 ("reflog", "refs/remotes/origin/other"))
        for number, (location, ref) in enumerate(cases, 1):
            with self.subTest(location=location, ref=ref):
                path, commit = self.unpublished_copy(number)
                _ = worktree_records.git(self.source, "update-ref", ref, commit)
                if location == "reflog":
                    _ = worktree_records.git(path, "checkout", "--detach", self.commit)
                status, printed = self.run_sweep("remove")
                self.assertEqual(status, 0, printed)
                self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
                self.assertFalse(path.exists())
                self.assertEqual(worktree_records.git(self.source, "rev-parse", ref + "^{commit}").stdout.strip(), commit)

    def test_expired_copy_with_only_equal_reflog_changes_goes(self) -> None:
        path, tip = self.unpublished_copy(1)
        _ = worktree_records.git(path, "checkout", "--detach", self.commit)
        _ = (self.source / "source.txt").write_text("unpublished 1")
        main = commit_repository(self.source, "Publish the same change")
        _ = worktree_records.git(self.source, "update-ref", "refs/remotes/origin/main", main)
        self.assertNotEqual(tip, main)
        self.assertEqual(worktree_records.git(path, "for-each-ref", "--contains", tip).stdout, "")
        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertFalse(path.exists())

    def test_expired_copy_with_equal_changes_on_main_goes(self) -> None:
        path, head = self.unpublished_copy(1)
        _ = (self.source / "other.txt").write_text("other work")
        _ = commit_repository(self.source, "Other work")
        _ = (self.source / "source.txt").write_text("unpublished 1")
        main = commit_repository(self.source, "The same change")
        self.assertEqual(worktrees.git(self.source, "update-ref", "refs/remotes/origin/main", main).returncode, 0)
        self.assertTrue(equal_changes.on_main(path, head, "refs/remotes/origin/main"))
        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertFalse(path.exists())

    def unpublished_copy(self, number: int) -> tuple[Path, str]:
        path = self.idle_copy(number)
        _ = (path / "source.txt").write_text(f"unpublished {number}")
        return path, commit_repository(path, f"Work in copy {number}")

    def notice_inbox(self) -> Path:
        holder = duty_holder_fixture(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS)
        keeper = duty_holder_fixture(staff.Duty.KEPT_BRANCHES, "bob")
        _ = (self.root / "staff.json").write_text(staff.StaffSnapshot((holder, keeper)).encode())
        sender = self.root / "sender.py"
        _ = sender.write_text("""import json, sys
from pathlib import Path
with Path.home().joinpath("inbox").open("a") as output:
    print(json.dumps(sys.argv[sys.argv.index("--text") + 1]), file=output)
status = int(Path.home().joinpath("status").read_text())
if status == 1:
    print("QUEUED: test")
sys.exit(status)
""")
        _ = (self.root / "status").write_text("0")
        _ = self.enterContext(mock.patch.object(session_send, "SEND_SCRIPT", sender))
        return self.root / "inbox"

    def test_retired_copy_keeps_uncommitted_ignored_and_busy_work_outside_main(self) -> None:
        _ = (self.source / ".git/info/exclude").write_text("private.txt\n")
        reasons = checkout_safety.WorktreeKeepReason
        for number, reason in enumerate((reasons.DIRTY, reasons.IGNORED_FILES, reasons.IN_USE), 1):
            with self.subTest(reason=reason):
                path, tip = self.unpublished_copy(number)
                if reason is not reasons.IN_USE:
                    name = "source.txt" if reason is reasons.DIRTY else "private.txt"
                    _ = (path / name).write_text("unsaved")
                working = path if reason is reasons.IN_USE else self.root
                observed: dict[Path, checkout_safety.WorktreeKeepReason] = {}
                with chdir(working), self.assertRaisesRegex(finished_output.CopyCheckoutKept, reason.value):
                    _ = finished_output.check_numbered_checkout(
                        path, path, observed.__setitem__, delete_started=False, retired=True,
                        read_directories=lambda: checkout_safety.ProcessDirectoriesRead(
                            (checkout_safety.ProcessDirectory(os.getpid(), Path.cwd()),)))
                if reason is reasons.IN_USE:
                    self.assertNotIn(path, observed)
                else:
                    self.assertEqual(observed[path], reason)
                self.assertEqual(worktrees.git(path, "rev-parse", "HEAD").stdout.strip(), tip)
                self.assertEqual(worktrees.git(self.source, "for-each-ref", "refs/rescue").stdout, "")

    def test_retired_copy_with_an_own_commit_beside_its_head_stays(self) -> None:
        path, other = self.unpublished_copy(1)
        _ = worktrees.git(path, "checkout", "--detach", self.commit)
        _ = (path / "source.txt").write_text("the work at HEAD")
        head = commit_repository(path, "The work at HEAD")

        def check() -> checkout_safety.CheckedRetiredHead | None:
            return finished_output.check_numbered_checkout(path, path, observed.__setitem__, delete_started=False, retired=True)

        observed: dict[Path, checkout_safety.WorktreeKeepReason] = {}
        with self.assertRaisesRegex(finished_output.CopyCheckoutKept,
                                    f"no branch, tag or rescue ref holds: {other[:12]}; owner: unit"):
            _ = check()
        self.assertEqual(observed, {path: checkout_safety.WorktreeKeepReason.OWN_COMMITS})
        _ = worktrees.git(self.source, "branch", "saved", other)
        checked = check()
        assert checked is not None
        self.assertEqual(checked.commit, head)

    def test_retired_copy_survives_failed_write_wrong_ref_and_changed_head(self) -> None:
        inbox = self.notice_inbox()
        for number, case in enumerate(("write", "wrong ref", "changed HEAD", "during status"), 1):
            with self.subTest(case=case):
                path, tip = self.unpublished_copy(number)
                ref = worktrees.discarded_ref(f"unit-{number}", tip)
                notices = sweep.SweepNotices(observed={path})
                retired = sweep.RetiredBuildSweep(build_folders.build_root(), frozenset({"unit"}), notices)
                if case == "write":
                    lock = self.source / ".git" / (ref + ".lock")
                    lock.parent.mkdir(parents=True)
                    lock.touch()
                    reason = "cannot lock ref"
                elif case == "wrong ref":
                    _ = worktrees.git(self.source, "update-ref", ref, self.commit)
                    reason = "does not hold"
                else:
                    reason = "HEAD changed"

                def save(head: checkout_safety.CheckedRetiredHead) -> None:
                    retired.rescue(path, head, preview=False)
                    if case == "changed HEAD":
                        _ = worktrees.git(path, "reset", "--hard", self.commit)

                with ExitStack() as stack, redirect_stdout(io.StringIO()) as output:
                    if case == "during status":
                        # Switch HEAD just before the second inspection runs the real status command.
                        git = shutil.which("git")
                        assert git is not None
                        wrapper = self.root / "git"
                        _ = wrapper.write_text("""#!/bin/sh
if [ "$1" = "--no-optional-locks" ] && [ "$2" = status ] && [ -f "$saved" ]; then
    "$real_git" reset --hard "$other_tip" >/dev/null || exit 1
fi
exec "$real_git" "$@"
""")
                        wrapper.chmod(0o700)
                        _ = cast(object, stack.enter_context(mock.patch.dict(
                            os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}", real_git=git,
                            saved=str(self.source / ".git" / ref), other_tip=self.commit)))
                    _ = finished_output.remove_finished_numbered_copy(
                        finished_output.FinishedNumberedCopy(path), cutoff="any age",
                        on_kept=notices.kept_checkouts.__setitem__, require_saved=save, require_retirement=lambda: None)
                self.assertIn(reason, output.getvalue())
                notices.publish()
                message = inbox.read_text().splitlines()[-1]
                self.assertIn(reason, message)
                self.assertIn(str(path), message)
                if case == "write":
                    self.assertEqual(sweep.pending_rescues(), [])
                    self.assertEqual(list(sweep.rescue_directory().glob("*.json")), [])
                self.assertEqual(worktrees.git(path, "rev-parse", "HEAD").stdout.strip(),
                                 self.commit if case in ("changed HEAD", "during status") else tip)

    def test_stopped_sweep_retries_one_message_for_all_saved_commits(self) -> None:
        inbox = self.notice_inbox()
        stopped = sweep.RetiredBuildSweep(build_folders.build_root(), frozenset({"unit"}), sweep.SweepNotices())
        other = self.root / "other.git"
        _ = worktrees.git(self.root, "init", "--bare", str(other))
        heads: dict[Path, checkout_safety.CheckedRetiredHead] = {}
        for number in (1, 2):
            path, tip = self.unpublished_copy(number)
            heads[path] = checkout_safety.CheckedRetiredHead(tip, self.source, True)
            _ = worktrees.git(other, "fetch", str(self.source), tip)
            ref = worktrees.discarded_ref(f"unit-{number}", tip)
            with mock.patch.dict(os.environ, GIT_DIR=str(other)):
                stopped.rescue(path, heads[path], preview=False)
            self.assertEqual(worktrees.git(self.source, "rev-parse", ref).stdout.strip(), tip)
            self.assertEqual(worktrees.git(other, "for-each-ref", ref).stdout, "")
        kept = {self.idle_copy(3): checkout_safety.WorktreeKeepReason.DIRTY,
                self.idle_copy(4): checkout_safety.WorktreeKeepReason.IGNORED_FILES}
        sweep.SweepNotices(observed=set(kept), kept_checkouts=kept).publish()
        notice, = inbox.read_text().splitlines()
        self.assertIn("2 build folders need a person before removal:", notice)
        for folder, reason in kept.items():
            self.assertIn(f"{folder}: {reason.value}", notice)
        self.assertNotIn("Work in copy", notice)
        inbox.unlink()
        # Exit 1 with the QUEUED header is an accepted message. The last pass sends no second message.
        for status, count in ((3, 1), (1, 2), (0, 2)):
            with self.subTest(status=status, count=count), redirect_stdout(io.StringIO()) as printed:
                _ = (self.root / "status").write_text(str(status))
                retired = sweep.RetiredBuildSweep(
                    build_folders.build_root(), frozenset({"unit"}), sweep.SweepNotices(), heads=dict(heads),
                    rows=dict.fromkeys(heads, sweep.RetiredBuildStep.COPY))
                with mock.patch.dict(os.environ, GIT_DIR=str(other)):
                    retired.announce()
                messages = inbox.read_text().splitlines()
                self.assertEqual(len(messages), count, printed.getvalue())
                self.assertEqual(messages[0], messages[-1])
                self.assertIn("2 build folders have commits that are not on main.", messages[-1])
                self.assertEqual(set(retired.rows), set() if status == 3 else set(heads))
                for number, (path, head) in enumerate(heads.items(), 1):
                    self.assertIn(f"{head.commit} Work in copy {number}", messages[-1])
                    reason = f"kept {str(path)!r}: the message about its commit {head.commit} failed"
                    self.assertEqual(reason in printed.getvalue(), status == 3)

    def test_exit_1_accepts_a_message_only_if_the_sender_confirms_the_queue(self) -> None:
        inbox = self.notice_inbox()
        _ = (self.root / "status").write_text("1")
        path, tip = self.unpublished_copy(1)
        head = checkout_safety.CheckedRetiredHead(tip, self.source, True)
        broken = self.root / "broken_sender.py"
        _ = broken.write_text('raise RuntimeError("disk full")\n')
        for script, rows, sent_to in (
                (broken, [], [""]),
                (session_send.SEND_SCRIPT, [path], [f"staff:{duty_holder_fixture(staff.Duty.KEPT_BRANCHES, 'bob').id}"])):
            with (self.subTest(script=script.name), mock.patch.object(session_send, "SEND_SCRIPT", script),
                  redirect_stdout(io.StringIO()) as printed):
                retired = sweep.RetiredBuildSweep(
                    build_folders.build_root(), frozenset({"unit"}), sweep.SweepNotices(), heads={path: head},
                    rows={path: sweep.RetiredBuildStep.COPY})
                retired.announce()
                self.assertEqual(list(retired.rows), rows, printed.getvalue())
                self.assertEqual("RuntimeError: disk full" in printed.getvalue(), script == broken)
                self.assertEqual([notice.sent_to for notice in sweep.pending_rescues()], sent_to)
        self.assertEqual(len(inbox.read_text().splitlines()), 1)

    def test_failed_save_keeps_its_folder_and_the_others_continue(self) -> None:
        inbox = self.notice_inbox()
        heads: dict[Path, checkout_safety.CheckedRetiredHead] = {}
        for number in (1, 2, 3):
            path, tip = self.unpublished_copy(number)
            heads[path] = checkout_safety.CheckedRetiredHead(tip, self.source, True)
        locked, wrong, good = heads
        lock = self.source / ".git" / (worktrees.discarded_ref("unit-1", heads[locked].commit) + ".lock")
        lock.parent.mkdir(parents=True)
        lock.touch()
        _ = worktrees.git(self.source, "update-ref", worktrees.discarded_ref("unit-2", heads[wrong].commit), self.commit)
        retired = sweep.RetiredBuildSweep(build_folders.build_root(), frozenset({"unit"}), sweep.SweepNotices(),
                                          heads=heads, rows=dict.fromkeys(heads, sweep.RetiredBuildStep.COPY))
        with redirect_stdout(io.StringIO()) as printed, redirect_stderr(io.StringIO()):
            retired.announce()
        self.assertEqual(list(retired.rows), [good])
        for path, reason in ((locked, "cannot lock ref"), (wrong, "does not hold")):
            row, = (line for line in printed.getvalue().splitlines() if str(path) in line)
            self.assertIn(f"kept {str(path)!r}: {checkout_safety.WorktreeKeepReason.RESCUE_FAILED.value}", row)
            self.assertIn(reason, row)
        message, = inbox.read_text().splitlines()
        self.assertIn("1 build folder has commits that are not on main.", message)
        self.assertIn(heads[good].commit, message)
        retired.require_told(good, heads[good])

    def test_accepted_message_counts_without_its_mark_and_a_bad_record_keeps_the_folder(self) -> None:
        inbox = self.notice_inbox()
        path, first = self.unpublished_copy(1)
        _ = (path / "source.txt").write_text("later work")
        later = commit_repository(path, "Later work")
        heads = [checkout_safety.CheckedRetiredHead(commit, self.source, True) for commit in (first, later)]

        def retired_sweep() -> sweep.RetiredBuildSweep:
            return sweep.RetiredBuildSweep(
                build_folders.build_root(), frozenset({"unit"}), sweep.SweepNotices(), heads={path: heads[1]},
                rows={path: sweep.RetiredBuildStep.COPY})

        retired = retired_sweep()
        retired.rescue(path, heads[0], preview=False)
        keeper = duty_holder_fixture(staff.Duty.KEPT_BRANCHES, "bob").id
        recipients = [duty_alert.Recipient(keeper), duty_alert.Recipient(keeper, staff.Duty.KEPT_BRANCHES)]
        with (mock.patch.object(sweep, "saved_commit_recipient", side_effect=recipients),
              mock.patch.object(sweep.RescueNotice, "mark_sent", side_effect=OSError("disk full")),
              redirect_stdout(io.StringIO()) as printed, redirect_stderr(io.StringIO()) as errors):
            retired.announce()
        self.assertEqual((printed.getvalue(), list(retired.rows)), ("", [path]))
        self.assertEqual(errors.getvalue().count("lint sweep: cannot mark "), 2)
        self.assertIn("disk full", errors.getvalue())
        message, = inbox.read_text().splitlines()
        self.assertIn(f"No staff row holds {staff.Duty.KEPT_BRANCHES};", message)
        self.assertIn("1 build folder has commits that are not on main.", message)
        self.assertIn(f"{first} Work in copy 1", message)
        self.assertIn(f"{later} Later work", message)
        retired.require_told(path, heads[1])

        for record in sweep.rescue_directory().glob("*.json"):
            _ = record.write_text("{}")
        retired = retired_sweep()
        with redirect_stderr(io.StringIO()) as errors:
            retired.announce()
        self.assertIn("cannot verify", errors.getvalue())
        reasons = checkout_safety.WorktreeKeepReason
        for head, reason in ((heads[1], reasons.COMMIT_UNTOLD), (heads[0], reasons.HEAD_CHANGED)):
            with self.assertRaisesRegex(finished_output.CopyCheckoutKept, reason.value):
                retired.require_told(path, head)
            self.assertEqual(retired.notices.kept_checkouts[path], reason)

    def test_retired_copy_with_a_commit_that_no_message_named_stays(self) -> None:
        inbox = self.notice_inbox()
        path, tip = self.unpublished_copy(1)

        def sweep_copy(commit: str) -> str:
            notices = sweep.SweepNotices()
            retired = sweep.RetiredBuildSweep(
                build_folders.build_root(), frozenset({"unit"}), notices,
                heads={path: checkout_safety.CheckedRetiredHead(commit, self.source, True)},
                rows={path: sweep.RetiredBuildStep.COPY})
            with redirect_stdout(io.StringIO()) as printed:
                retired.announce()
                _ = finished_output.remove_finished_numbered_copy(
                    finished_output.FinishedNumberedCopy(path), cutoff="any age", require_retirement=lambda: None,
                    on_kept=notices.kept_checkouts.__setitem__, require_saved=lambda head: retired.require_told(path, head))
                retired.clear_rescues()
            return printed.getvalue()

        _ = (path / "source.txt").write_text("later work")
        later = commit_repository(path, "Later work")
        self.assertIn("HEAD changed", sweep_copy(tip))
        self.assertEqual(worktrees.git(path, "rev-parse", "HEAD").stdout.strip(), later)
        self.assertIn("removed numbered copy", sweep_copy(later))
        self.assertFalse(path.exists())
        self.assertEqual(len(inbox.read_text().splitlines()), 2)
        self.assertEqual(list(sweep.rescue_directory().glob("*.json")), [])

    def test_saved_commit_goes_to_the_producer_on_record_or_to_the_kept_branches_holder(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, SHUTDOWN_STATE_DIR=str(self.root / "shutdown")))
        keeper = duty_holder_fixture(staff.Duty.KEPT_BRANCHES, "bob")
        producer = duty_holder_fixture(staff.Duty.GO_COPIES, "producer")
        parent = staff.StaffRow(staff.StaffId("s00000000001"), "showrunner", "studio", staff.ReportsTo(producer.id),
                                current_session=staff.StaffId("s00000000001"))
        gone = replace(producer, exited=staff.Exited("2026-01-01T00:00:00+00:00", "operator", "test"))
        folder = retired_units.record_folder()
        folder.mkdir(parents=True)
        for case, rows, owner, expected in (
                ("producer", (keeper, producer, parent), parent.id, producer.id),
                ("exited producer", (keeper, gone, parent), parent.id, keeper.id),
                ("showrunner absent", (keeper, producer), parent.id, keeper.id),
                ("no parent on record", (keeper, producer, parent), "", keeper.id)):
            with self.subTest(case=case):
                _ = (folder / "s00000000002.json").write_text(json.dumps(
                    {"staff_id": "s00000000002", "name": "Garden", "former_names": [], "retired_ns": 1, "parent": owner}))
                with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(rows)):
                    self.assertEqual(sweep.saved_commit_recipient("garden").staff_id, expected)

    def test_expired_copy_with_a_live_process_stays(self) -> None:
        path = self.idle_copy(1)
        with subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], 10)[0], "The child did not start.")
                self.assertEqual(child.stdout.readline(), "ready\n")
                if sys.platform == "linux":
                    proc = self.root / "proc"
                    proc.mkdir()
                    (proc / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
                    scan = tmp_sweep.process_paths(str(proc), str(path), user_processes_only=True)
                else:
                    scan = tmp_sweep.ProcessUsesKnown([(str(path), child.pid, tmp_sweep.WORKS_IN)])
                with mock.patch.object(tmp_sweep, "removal_process_paths", return_value=scan):
                    status, printed = self.run_sweep("remove")
            finally:
                _ = child.communicate(timeout=10)
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(path)!r}: a process works in the checkout (pid {child.pid} ", printed)
        self.assertTrue((path / "source.txt").is_file())
        self.assertNotIn('"copy release"', self.records())

    def test_expired_copy_is_checked_again_after_listing(self) -> None:
        path = self.idle_copy(1)
        claim = build_copies.claim_unused_build_folder

        def add_work(candidate: Path) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            _ = (candidate / "source.txt").write_text("new work\n")
            return claim(candidate)

        with (mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=add_work),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"listed for removal: {path}", printed)
        self.assertIn(f"kept {str(path)!r}: the worktree has tracked or untracked changes", printed)
        self.assertEqual((path / "source.txt").read_text(), "new work\n")
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopySource)
        send.assert_called_once_with(((path, finished_worktrees.WorktreeKeepReason.DIRTY.value),), mock.ANY)
        self.assertNotIn('"copy release"', self.records())

    def test_saved_removal_resumes_after_a_stopped_delete(self) -> None:
        path = self.idle_copy(1)
        stage = interrupt_copy_after_staging(path)
        # A delete that stopped in the middle leaves the staged checkout with deleted files.
        (stage / "source.txt").unlink()
        (stage / "target/package/verify-lint-copy").mkdir(parents=True)
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertNotIn(f"kept {str(path)!r}", printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertFalse(stage.exists())
        send.assert_not_called()
        self.assertIn('"copy release"', self.records())

    def test_saved_removal_keeps_a_staged_checkout_with_a_live_process(self) -> None:
        path = self.idle_copy(1)
        stage = interrupt_copy_after_staging(path)
        scan = tmp_sweep.ProcessUsesKnown([(str(stage), FIRST_FIXTURE_PID, tmp_sweep.WORKS_IN)])
        with mock.patch.object(tmp_sweep, "removal_process_paths", return_value=scan):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(path)!r}: a process works in the checkout", printed)
        self.assertTrue(stage.is_dir())

    def test_stage_of_a_copy_stays_without_the_approval_of_copies(self) -> None:
        path = self.idle_copy(1)
        stage = interrupt_copy_after_staging(path)

        def fault(kind: removal_approval.RemovalKind) -> str:
            return "idle copies wait" if kind is removal_approval.RemovalKind.IDLE_COPY else ""

        with (mock.patch.object(removal_approval, "approval_fault", side_effect=fault),
              subprocess.Popen([sys.executable, "-c", HOLD, str(stage)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True) as child):
            assert child.stdout is not None
            self.assertEqual(child.stdout.readline(), "ready\n")
            status, printed = self.run_sweep("remove")
            _ = child.communicate(timeout=10)
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(stage)!r}: the removal of the numbered copy {path} owns this stage", printed)
        self.assertTrue(stage.is_dir())

    def test_saved_removal_with_no_started_delete_keeps_the_git_checks(self) -> None:
        # The hand command and the unit release save a removal with no Git check.
        path = self.idle_copy(1)
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
        _ = (path / "untracked.txt").write_text("unsaved work\n")
        for mode in ("report", "remove"):
            with self.subTest(mode=mode), mock.patch.object(sweep, "send_sweep_keep") as send:
                status, printed = self.run_sweep(mode)
                self.assertEqual(status, 0, printed)
                self.assertIn(f"kept {str(path)!r}: the worktree has tracked or untracked changes", printed)
                self.assertNotIn(f"removed numbered copy {str(path)!r}", printed)
                if mode == "report":
                    send.assert_called_once_with(((path, finished_worktrees.WorktreeKeepReason.DIRTY.value),), mock.ANY)
                else:
                    send.assert_not_called()
        self.assertEqual((path / "untracked.txt").read_text(), "unsaved work\n")
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)
        self.assertNotIn('"copy release"', self.records())

    def test_report_keeps_a_copy_with_uncommitted_work_off_the_manual_list(self) -> None:
        path = self.idle_copy(1)
        _ = (path / "untracked.txt").write_text("unsaved work\n")
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            status, printed = self.run_sweep("report")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(path)!r}: the worktree has tracked or untracked changes", printed)
        self.assertNotIn(f"kept for a manual removal list: {path}", printed)
        lists = list((self.root / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1)
        self.assertNotIn(str(path), lists[0].read_text())
        send.assert_called_once_with(((path, finished_worktrees.WorktreeKeepReason.DIRTY.value),), mock.ANY)
        self.assertTrue((path / "untracked.txt").is_file())

    def test_remove_mode_keeps_a_copy_refused_by_the_claim_and_continues(self) -> None:
        busy = self.idle_copy(1)
        free = self.idle_copy(2)
        claim = build_copies.claim_unused_build_folder

        def claim_copy(path: Path) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            if path == busy:
                raise build_copies.BuildFolderInUse("copy started after listing")
            return claim(path)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim_copy) as claim_again:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 1, printed)
        self.assertEqual(claim_again.call_args_list, [mock.call(busy), mock.call(free)])
        self.assertIn(f"kept {str(busy)!r}: copy started after listing\n", printed)
        self.assertIn(f"removed numbered copy {str(free)!r}\n", printed)
        self.assertTrue(busy.is_dir())
        self.assertFalse(free.exists())
        records = self.records()
        self.assertIn(str(free), records)
        self.assertNotIn(str(busy), records)

    def test_remove_mode_keeps_a_copy_after_a_write_in_test_runs_after_listing(self) -> None:
        path = self.idle_copy(1)
        runs = path / "target/test-runs"
        runs.mkdir(parents=True)
        self.age_copy_target(path)
        claim = build_copies.claim_unused_build_folder

        def claim_after_write(candidate: Path) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            _ = (runs / "result").write_text(CANARY)
            return claim(candidate)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim_after_write):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"listed for removal: {path}", printed)
        self.assertIn("expiry cutoff", printed)
        self.assertEqual((runs / "result").read_text(), CANARY)
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_keeps_a_copy_used_after_listing(self) -> None:
        path = self.idle_copy(1)
        claim = build_copies.claim_unused_build_folder

        def claim_after_use(candidate: Path) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            os.utime(candidate / build_folders.COPY_USE_STAMP, (self.now, self.now))
            return claim(candidate)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim_after_use) as claim_again:
            status, printed = self.run_sweep("remove")
        claim_again.assert_called_once_with(path)
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(path)!r}:", printed)
        self.assertIn("expiry cutoff", printed)
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def assert_registration_cleanup_failure_records_copy(self, failure: Exception) -> None:
        path = self.idle_copy(1)
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)

        with mock.patch.object(build_copies, "_remove_worktree_entry", side_effect=failure) as cleanup:
            status, printed = self.run_sweep("remove")
        cleanup.assert_called_once_with(record, mock.ANY, mock.ANY, frozenset())
        self.assertEqual(status, 1, printed)
        self.assertFalse(path.exists())
        self.assertTrue(record.git_directory.is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)
        self.assertNotIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertIn(f"kept Git entry for {str(path)!r}: {failure}\n", printed)

    def test_remove_mode_records_a_copy_when_git_registration_cleanup_fails(self) -> None:
        self.assert_registration_cleanup_failure_records_copy(build_copies.CopyGitFailure("Git cleanup failed"))

    def test_remove_mode_records_a_copy_when_git_registration_file_is_missing(self) -> None:
        self.assert_registration_cleanup_failure_records_copy(FileNotFoundError("Git entry file is missing"))

    def test_remove_mode_records_a_copy_when_git_registration_cleanup_denies_access(self) -> None:
        self.assert_registration_cleanup_failure_records_copy(PermissionError("Git entry access denied"))

    def test_remove_mode_notices_a_protected_git_entry_after_checkout_removal(self) -> None:
        path = self.idle_copy(1)
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        may_remove = build_folders.may_remove_folder_tree

        def protect_git_entry(*candidates: Path) -> bool:
            return candidates != (record.git_directory,) and may_remove(*candidates)

        with (mock.patch.object(build_folders, "may_remove_folder_tree", side_effect=protect_git_entry),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("remove")
                self.assertEqual(status, 1, printed)
                self.assertFalse(path.exists())
                self.assertTrue(record.git_directory.is_dir())
                self.assertIsInstance(build_folders.numbered_copy_record(path),
                                      build_folders.NumberedCopyRemovalPending)
                self.assertEqual(send.call_count, expected)
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], ((path, f"{record.git_directory}: the Git worktree entry changed or is protected"),))
        self.assertEqual(self.records().count('"copy release"'), 1)

    def test_remove_mode_keeps_a_copy_when_folder_removal_fails(self) -> None:
        path = self.idle_copy(1)
        failure = OSError("cannot remove the checkout")
        with mock.patch.object(build_folders, "_remove_build_folder", side_effect=failure):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 1, printed)
        self.assertIn(f"kept {str(path)!r}: {failure}\n", printed)
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_notices_a_repeated_guard_refusal_after_the_claim(self) -> None:
        path = self.idle_copy(1)
        with (mock.patch.object(build_folders, "_remove_build_folder",
                                return_value=build_folders.FolderRemovalResult.PROTECTED),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("remove")
                self.assertEqual(status, 1, printed)
                self.assertEqual(send.call_count, expected)
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], ((path, f"{path}: the guarded removal kept the copy"),))
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_sends_no_notice_when_a_lease_arrives_after_the_claim(self) -> None:
        path = self.idle_copy(1)
        folder_has_old_use = cast(Callable[[Path, float], bool], getattr(build_folders, "_folder_has_old_use"))
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            for _ in range(2):
                with ExitStack() as leases:
                    reads = 0

                    def take_late_lease(candidate: Path, cutoff: float) -> bool:
                        nonlocal reads
                        expired = folder_has_old_use(candidate, cutoff)
                        reads += 1
                        if reads == 2:
                            lease = leases.enter_context(build_folders.folder_removal_lease(candidate))
                            self.assertIsInstance(lease, build_folders.HeldFolderRemovalLease)
                        return expired

                    with mock.patch.object(build_folders, "_folder_has_old_use", side_effect=take_late_lease):
                        status, printed = self.run_sweep("remove")
                    self.assertEqual(status, 1, printed)
                    self.assertEqual(reads, 2)
                self.assertTrue(path.is_dir())
        send.assert_not_called()
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_finishes_a_saved_removal_with_a_recent_use_stamp(self) -> None:
        path = self.idle_copy(1)
        os.utime(path / build_folders.COPY_USE_STAMP, (self.now, self.now))
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)

        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"{path} (sweep, saved numbered copy removal)", printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        for entry in (path, record.git_directory, build_folders.lease_path(path), path.with_suffix(".lock")):
            self.assertFalse(os.path.lexists(entry), entry)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)

    def test_report_checks_the_saved_copy_and_its_stage(self) -> None:
        path = self.idle_copy(1)
        stage = interrupt_copy_after_staging(path)
        for location in (path, stage):
            with self.subTest(location=location):
                uses = tmp_sweep.ProcessUsesKnown([(str(location / "target"), FIRST_FIXTURE_PID, tmp_sweep.WORKS_IN)])
                with mock.patch.object(tmp_sweep, "removal_process_paths", return_value=uses):
                    status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertIn(f"kept {str(path)!r}: a process works in the checkout (pid {FIRST_FIXTURE_PID} ", printed)
                self.assertNotIn(f"{path} (sweep, saved numbered copy removal)", printed)
                self.assertNotIn(f"{stage} (sweep, expired build folder)", printed)
        status, printed = self.run_sweep("report")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"{path} (sweep, saved numbered copy removal)", printed)
        self.assertNotIn(f"{stage} (sweep, expired build folder)", printed)
        self.assertTrue(stage.is_dir())

    @unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
    def test_remove_mode_removes_an_idle_numbered_copy_in_bubblewrap(self) -> None:
        self.run_in_bubblewrap("test_remove_mode_removes_an_idle_numbered_copy_and_records_it")

    @unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
    def test_stage_of_a_copy_stays_in_bubblewrap(self) -> None:
        self.run_in_bubblewrap("test_stage_of_a_copy_stays_without_the_approval_of_copies")

    def run_in_bubblewrap(self, test: str) -> None:
        sandbox = RemovalSandbox(self.root / "sandbox")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python(
            "-c", """
import os
import sys
import unittest

sys.path.insert(0, sys.argv.pop(1))
os.environ["PATH"] = sys.argv.pop(1) + os.pathsep + os.environ["PATH"]
from scripts.lint.test_sweep_finished import FinishedNumberedCopyTests

FinishedNumberedCopyTests.fixed_process_check = False
unittest.main(module=None)
""",
            str(LINUX_CHECKOUT), str(Path(git).resolve().parent),
            f"scripts.lint.test_sweep_finished.FinishedNumberedCopyTests.{test}",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


PROOF = """
from pathlib import Path
import subprocess
import sys

checkout, hold = sys.argv[1:]
build = Path("/build/proof/unit")
holders = []
for folder in (build / "busy-cwd/debug", build / "merged"):
    child = subprocess.Popen([sys.executable, "-c", hold, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""
PRIVATE = Path("/build/proof/unit")
PERSON_FILES = {
    "in-tmp": "tmp/times.wN8te6wh/merge.log",
    "in-runs": "test-runs/times.txt",
    "in-debug": "debug/notes.md",
    "in-triple": "x86_64-unknown-linux-gnu/debug/notes.md",
    "in-shots": "shots/before.png",
}
BUSY = {
    "in-tmp": "no build tool makes these names: tmp/times.wN8te6wh",
    "in-runs": "no build tool makes these names: test-runs/times.txt",
    "in-debug": "no build tool makes these names: debug/notes.md",
    "in-triple": "no build tool makes these names: x86_64-unknown-linux-gnu/debug/notes.md",
    "in-shots": "no build tool makes these names: shots",
    "busy-cwd": "pid ",
    "busy-cargo": "the Cargo lock is busy: ",
    "busy-lease": "the folder or a child holds a lease",
}


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedFolderProofTests(unittest.TestCase):
    def run_sweep(self, mode: str) -> tuple[RemovalSandbox, dict[str, Path], str]:
        """Run the sweep in the sandbox with free, busy and linked folders."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/merged").mkdir(parents=True)
        folders = {name: output(build, name) for name in ("gone", *BUSY, "merged")}
        folders["test-runs"] = output(build, "one", repo="test-runs", unit="run")
        folders["copy"] = output(build, "7")
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        for name, file in PERSON_FILES.items():
            person = folders[name] / file
            person.parent.mkdir(parents=True, exist_ok=True)
            _ = person.write_text(CANARY)
        (folders["gone"] / "debug/deps").mkdir()
        (folders["gone"] / "debug/deps/escape").symlink_to(sandbox.home / "keep.txt")
        (build / "proof" / "unit" / "link").symlink_to(sandbox.home)
        # Cargo makes the .fingerprint folder of a build tree right after it takes the tree lock.
        (folders["busy-cargo"] / "debug" / ".fingerprint").mkdir()
        cargo = folders["busy-cargo"] / "debug" / ".cargo-lock"
        lease = build / "proof" / "unit" / "busy-lease.lock"
        for lock in (cargo, lease):
            _ = lock.write_text("")
        # A build in another process namespace holds these locks, so the process scan in the sandbox cannot see it.
        with open(cargo) as cargo_handle, open(lease) as lease_handle:
            fcntl.flock(cargo_handle, fcntl.LOCK_EX)
            fcntl.flock(lease_handle, fcntl.LOCK_SH)
            result = sandbox.python("-c", PROOF, str(LINUX_CHECKOUT), HOLD)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertIn(f"would remove {PRIVATE / 'gone'}: ", printed)
        for name, reason in BUSY.items():
            self.assertIn(f"kept {str(PRIVATE / name)!r}: {reason}", printed)
        for name in (*BUSY, "merged"):
            self.assertNotIn(f"would remove {PRIVATE / name}:", printed)
        self.assertNotIn("/build/test-runs", printed)
        self.assertNotIn(f"{PRIVATE / 'link'}:", printed)
        lists = list(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1, printed)
        rows = [removal_guard.ListedEntry.parse(line) for line in lists[0].read_text().splitlines()]
        self.assertEqual([(row.path, row.reason) for row in rows], [(PRIVATE / "gone", finished_output.FINISHED_REASON)])
        self.assertTrue(rows[0].fingerprint)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for name, path in folders.items():
            if name != "gone":
                self.assertEqual((path / "debug" / "output.d").read_text(), CANARY, path)
        return sandbox, folders, printed

    def test_report_mode_lists_only_free_finished_output_and_removes_nothing(self) -> None:
        _, folders, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        self.assertEqual((folders["gone"] / "debug" / "output.d").read_text(), CANARY)

    def test_remove_mode_removes_only_free_finished_output_and_records_it(self) -> None:
        sandbox, folders, printed = self.run_sweep("remove")
        self.assertIn(f"removed {str(PRIVATE / 'gone')!r}", printed)
        self.assertFalse(folders["gone"].exists())
        self.assertTrue((folders["gone"].parent / "link").is_symlink())
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)
        self.assertIn(str(PRIVATE / "gone"), records)


LEFTOVER_PROOF = """
from pathlib import Path
import subprocess
import sys

checkout = sys.argv[1]
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""
# A second process holds the publication name of the output while the sweep runs, as copies.py run does.
HELD_NAME_PROOF = """
from pathlib import Path
import subprocess
import sys

checkout = sys.argv[1]
python = str(Path(checkout) / "scripts/lib/py")
holder = subprocess.Popen([python, "-c", (
    "import sys\\n"
    "from pathlib import Path\\n"
    "sys.path.insert(0, sys.argv[1])\\n"
    "from scripts.lib import build_folders\\n"
    "with build_folders.hold_path_changes([Path(sys.argv[2])]):\\n"
    "    print('held', flush=True)\\n"
    "    sys.stdin.read()\\n"), checkout, sys.argv[2]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert holder.stdout is not None and holder.stdin is not None
assert holder.stdout.readline() == "held\\n"
result = subprocess.run([python, str(Path(checkout) / "scripts/lint/sweep.py"), "--unused-folders"],
                        capture_output=True, text=True)
holder.stdin.close()
_ = holder.wait()
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""
# A build changes each kind 3 part, or a Cargo record that its rule reads, after the check and before the Cargo lock.
CHANGED_AFTER_CHECK_PROOF = """
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import target_leftovers
from scripts.lint import sweep

check = target_leftovers.locked_leftover

def changed(path, cutoff, found=None):
    part = check(path, cutoff, found)
    if part_kind(path) is target_leftovers.Kind.OLD_UNIT:
        assert not isinstance(part, str), part
        if path.parent.parent.name == "build":
            record = path.with_name("fedcba9876543210") / "fingerprint"
            record.mkdir()
            (record / "lib-proof.json").write_text("{}")
        else:
            (path / "out/output").write_text((path / "out/output").read_text())
    return part

part_kind = target_leftovers.part_kind
with patch.object(target_leftovers, "locked_leftover", side_effect=changed):
    raise SystemExit(sweep.main(["--unused-folders"]))
"""
# A lint run makes its copy after the sweep listed the parts and before their removal.
LATE_LINT_COPY_PROOF = """
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import removal_guard
from scripts.lint import sweep

remove = removal_guard.remove_listed_rows

def copy_then_remove(*arguments, **options):
    Path("/build/proof/unit/live/target/package/verify-lint-copy").mkdir(parents=True)
    return remove(*arguments, **options)

with patch.object(removal_guard, "remove_listed_rows", copy_then_remove):
    raise SystemExit(sweep.main(["--unused-folders"]))
"""
# A build changes each kind 1 and kind 2 part after the check, while the sweep holds no Cargo lock. The old mtimes stay.
CHANGED_PART_PROOF = """
import fcntl
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import target_leftovers
from scripts.lint import sweep

check = target_leftovers.locked_leftover

def changed(path, cutoff, found=None):
    part = check(path, cutoff, found)
    assert not isinstance(part, str), part
    with open(target_leftovers.part_profile(path) / ".cargo-lock") as cargo:
        fcntl.flock(cargo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output = path / "output"
        times = output.stat()
        output.write_text(output.read_text())
        os.utime(output, ns=(times.st_atime_ns, times.st_mtime_ns))
    return part

with patch.object(target_leftovers, "locked_leftover", side_effect=changed):
    raise SystemExit(sweep.main(["--unused-folders"]))
"""
# A wrong record says that an output with three parts to remove has none. Then the daily form of the sweep runs.
WRONG_RECORD_PROOF = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import judged_outputs, target_leftovers
from scripts.lint import sweep

output = Path(sys.argv[2])
records = judged_outputs.JudgedOutputs()
records.save(output, target_leftovers.folder_times(output), None)
records.publish(None)
before = sorted(output.rglob("*"))
assert sweep.main(["--unused-folders"]) == 0
assert sorted(output.rglob("*")) == before, "the two-hour sweep changed the output"
print("the two-hour sweep removed nothing", flush=True)
raise SystemExit(sweep.main(["--unused-folders", "--judge-all"]))
"""
# A stop signal arrives while the first part is removed; the sweep finishes that part and stops.
SIGNAL_PROOF = """
import os
import signal
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import finished_output
from scripts.lint import sweep

remove = finished_output.remove_checked_entry

def signaled(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGTERM)
    return remove(*args, **kwargs)

with patch.object(finished_output, "remove_checked_entry", side_effect=signaled):
    raise SystemExit(sweep.main(["--unused-folders"]))
"""
LOCAL_CLAIM_PROOF = """
from functools import partial
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import finished_output
from scripts.lint import sweep
from scripts.mac_test import floor_claims

read_reply = floor_claims.claim_reader_reply

def local_reply(command, deadline):
    assert command[2:4] == ["--serve", "--host"], command
    return read_reply(command, deadline)

with (patch.object(floor_claims, "claim_reader_reply", side_effect=local_reply),
      patch.object(finished_output, "form_folder_use", partial(finished_output.form_folder_use, platform="darwin"))):
    raise SystemExit(sweep.main(["--unused-folders"]))
"""
OLD = 1_000_000_000
NEW = OLD + 1000


def write_fixed_folder_claim(sandbox: RemovalSandbox) -> Path:
    path = sandbox.host_path(sandbox.home / ".local/state/mac-test/claims/proof.json")
    path.parent.mkdir(parents=True)
    _ = path.write_text(json.dumps({
        "claim_id": "fixture-claim", "episode": "fixture-episode", "attempt": "fixture-attempt",
        "submitting_session": "fixture-session", "pid": 1, "proc_start": "fixture-start",
        "what": "proof tests", "worktree": str(sandbox.home / "rust/proof"),
        "since": "2026-01-01T00:00:00+00:00", "repo_key": "proof-key", "repo_name": "proof",
        "remote_host": "fixture-host",
    }))
    return path


def cargo_output(build: Path, name: str) -> dict[str, Path]:
    """Write a target folder with both Cargo layouts and three incremental sessions. Give its parts by name."""
    return cargo_profile(build / "proof" / "unit" / name / "debug")


def cargo_profile(profile: Path) -> dict[str, Path]:
    """Write one profile folder with both Cargo layouts and three incremental sessions. Give its parts by name."""
    parts = {
        "deps": profile / "deps",
        "fingerprint": profile / ".fingerprint",
        "examples": profile / "examples",
        "older": profile / "incremental" / "proof-0abc" / "s-a-1-svh",
        "newest": profile / "incremental" / "proof-0abc" / "s-b-2-svh",
        "working": profile / "incremental" / "proof-0abc" / "s-c-3-working",
        "unit": profile / "build" / "proof" / "0123456789abcdef",
    }
    for part in parts.values():
        part.mkdir(parents=True)
        _ = (part / "output").write_text(CANARY)
    _ = (profile / ".cargo-lock").write_text("")
    for key in ("deps", "fingerprint", "examples", "older", "working"):
        for path in (parts[key] / "output", parts[key]):
            os.utime(path, (OLD, OLD))
    for path in (parts["newest"] / "output", parts["newest"], parts["unit"] / "output", parts["unit"]):
        os.utime(path, (NEW, NEW))
    return parts


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class LeftoverPartProofTests(unittest.TestCase):
    """L2828 e: the sweep removes kind 1 and kind 2 parts of an output in use, and nothing else."""

    def run_sweep(self, mode: str, program: str = LEFTOVER_PROOF) -> tuple[RemovalSandbox, dict[str, Path], dict[str, Path], str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-leftover-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        for name in ("live", "held"):
            sandbox.host_path(sandbox.home / "worktrees/proof/unit" / name).mkdir(parents=True)
        live, held = cargo_output(build, "live"), cargo_output(build, "held")
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        (live["deps"] / "escape").symlink_to(sandbox.home / "keep.txt")
        for path in (live["deps"] / "escape", live["deps"]):
            os.utime(path, (OLD, OLD), follow_symlinks=False)
        # A build in another process namespace holds this lock, so the process scan in the sandbox cannot see it.
        with open(held["deps"].parent / ".cargo-lock") as cargo:
            fcntl.flock(cargo, fcntl.LOCK_EX)
            result = sandbox.python("-c", program, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        listed = {PRIVATE / "live/debug/deps", PRIVATE / "live/debug/.fingerprint",
                  PRIVATE / "live/debug/incremental/proof-0abc/s-a-1-svh"}
        self.assertEqual(printed.count("sweep parts of "), 1, printed)
        self.assertIn(f"sweep parts of {PRIVATE / 'live'}: {len(listed)} listed (", printed)
        lists = list(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1, printed)
        rows = [removal_guard.ListedEntry.parse(line) for line in lists[0].read_text().splitlines()]
        self.assertEqual({row.path for row in rows}, listed)
        self.assertEqual({row.anchor for row in rows}, {PRIVATE / "live"})
        self.assertTrue(all(row.fingerprint for row in rows))
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for key in ("examples", "newest", "working", "unit"):
            self.assertEqual((live[key] / "output").read_text(), CANARY, key)
        for key, path in held.items():
            self.assertEqual((path / "output").read_text(), CANARY, key)
        return sandbox, live, held, printed

    def test_report_mode_lists_the_parts_and_removes_nothing(self) -> None:
        _, live, _, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertEqual((live[key] / "output").read_text(), CANARY, key)

    def test_remove_mode_removes_only_the_listed_parts_and_records_them(self) -> None:
        sandbox, live, _, printed = self.run_sweep("remove")
        self.assertIn(f"sweep parts of {PRIVATE / 'live'}: 3 listed (", printed)
        self.assertIn(", 3 removed (", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertFalse(live[key].exists(), key)
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertEqual(records.count('"leftover part"'), 3, records)
        self.assertIn(", longest Cargo lock hold ", printed)

    def test_a_part_that_changes_after_the_check_and_before_the_lock_stays(self) -> None:
        """List 2901: the rule reads with no Cargo lock held, so a change until the lock keeps the part for the next run."""
        _, live, _, printed = self.run_sweep("remove", CHANGED_PART_PROOF)
        self.assertIn("; kept 3: a build changed the part, a sibling or a Cargo record after the check", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertEqual((live[key] / "output").read_text(), CANARY, key)


BUILD_OUTPUT_PROOF = """
from pathlib import Path
import subprocess
import sys

checkout, hold, listing, digest, *folders = sys.argv[1:]
holders = []
for folder in folders:
    child = subprocess.Popen([sys.executable, "-c", hold, folder], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lib/removal_guard.py"),
                         "remove", "--list", listing, "--sha256", digest], capture_output=True, text=True)
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class BuildOutputProofTests(unittest.TestCase):
    """List 2828: with its proof record, the build-output kind removes the listed rows of its four reasons only."""

    def sweep(self, sandbox: RemovalSandbox, *arguments: str) -> Path:
        """Run one sweep that only lists. Give its removal list."""
        result = sandbox.script("scripts/lint/sweep.py", *arguments)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        [listing] = [line.removeprefix("removal list: ") for line in result.stdout.splitlines()
                     if line.startswith("removal list: ")]
        return Path(listing)

    def rows(self, sandbox: RemovalSandbox, listing: Path) -> list[removal_guard.ListedEntry]:
        return [removal_guard.ListedEntry.parse(line) for line in sandbox.host_path(listing).read_text().splitlines()]

    def remove(self, sandbox: RemovalSandbox, listing: Path, *used: Path) -> str:
        """Remove the rows of one list while a process works in each used folder."""
        digest = hashlib.sha256(sandbox.host_path(listing).read_bytes()).hexdigest()
        result = sandbox.python("-c", BUILD_OUTPUT_PROOF, str(LINUX_CHECKOUT), HOLD, str(listing), digest, *map(str, used))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_the_timer_removes_no_row_without_the_approval(self) -> None:
        """A finished folder, an old-layout part and an older session stay with the proof record and no approval."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-build-approval-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.withdraw(removal_approval.RemovalKind.BUILD_OUTPUT)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        self.assertTrue(sandbox.host_path(sandbox.home / "sweep" / sweep.BUILD_OUTPUT_RULE.record).is_file())
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/live").mkdir(parents=True)
        _ = output(build, "gone")
        _ = cargo_output(build, "live")
        before = inventory(build)
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        [listing] = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]
        parts = PRIVATE / "live/debug"
        self.assertEqual({row.path for row in rows}, {
            PRIVATE / "gone", parts / "deps", parts / ".fingerprint", parts / "incremental/proof-0abc/s-a-1-svh"})
        self.assertEqual({sweep.row_kind(row) for row in rows}, {removal_approval.RemovalKind.BUILD_OUTPUT})
        after = inventory(build)
        self.assertEqual({path: after.get(path) for path in before}, before, printed)
        fault = approval_fault_line(removal_approval.RemovalKind.BUILD_OUTPUT, sandbox.home)
        self.assertIn(f"kept {str(PRIVATE / 'gone')!r}: {fault}", printed)
        self.assertRegex(printed, rf"(?m)^sweep parts of {PRIVATE / 'live'}: 3 listed .*; kept 3: {re.escape(fault)}")

    def test_only_unchanged_free_rows_of_the_four_reasons_go(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-build-output-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        proof = sandbox.host_path(sandbox.home / "sweep" / sweep.BUILD_OUTPUT_RULE.record)
        proof.unlink()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "report")
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        finished = {name: output(build, name) for name in ("gone", "gone-busy", "gone-used", "gone-changed", "gone-other")}
        for name in ("idle", "live", "live-busy", "live-used", "live-changed"):
            sandbox.host_path(sandbox.home / "worktrees/proof/unit" / name).mkdir(parents=True)
        idle = output(build, "idle")
        live = {name: cargo_output(build, name) for name in ("live", "live-busy", "live-used", "live-changed")}
        parts = {PRIVATE / name / "debug" / part for name in live
                 for part in ("deps", ".fingerprint", "incremental/proof-0abc/s-a-1-svh")}

        listing = self.sweep(sandbox, "--unused-folders")
        # The proof record names three lists. Copies of one list stand for the other two report runs.
        lists = [listing, *(listing.with_name(f"sweep-{index:032x}.jsonl") for index in range(2))]
        for copied in lists[1:]:
            _ = shutil.copyfile(sandbox.host_path(listing), sandbox.host_path(copied))
        rows = self.rows(sandbox, listing)
        self.assertEqual({row.path for row in rows}, {*parts, *(PRIVATE / name for name in finished)})
        rows += self.rows(sandbox, self.sweep(sandbox, "--target-dir", str(PRIVATE / "idle")))
        self.assertEqual({row.reason for row in rows}, sweep.BUILD_OUTPUT_REASONS)
        self.assertEqual({sweep.row_kind(row) for row in rows}, {removal_approval.RemovalKind.BUILD_OUTPUT})
        other = "expired build folder"
        rows = [replace(row, reason=other) if row.path == PRIVATE / "gone-other" else row for row in rows]
        reviewed = listing.with_name("reviewed.jsonl")
        _ = sandbox.host_path(reviewed).write_text("".join(f"{row.line()}\n" for row in rows))

        before = inventory(build)
        printed = self.remove(sandbox, reviewed)
        self.assertEqual(printed.count("old build output waits for the build-output proof record"), len(rows) - 1, printed)
        self.assertEqual(inventory(build), before, printed)

        proved = sandbox.script("scripts/lint/sweep.py", "prove", "build-output", *map(str, lists))
        self.assertEqual(proved.returncode, 0, proved.stdout + proved.stderr)
        self.assertTrue(proof.is_file())
        for folder in (finished["gone-changed"] / "debug", *(live["live-changed"][key] for key in ("deps", "fingerprint", "older"))):
            _ = (folder / "new-output").write_text(CANARY)
        before = inventory(build)
        with ExitStack() as builds:
            # A build in another process namespace holds these leases.
            for name in ("gone-busy", "live-busy"):
                fcntl.flock(builds.enter_context((build / "proof/unit" / f"{name}.lock").open("w")), fcntl.LOCK_EX)
            printed = self.remove(sandbox, reviewed, PRIVATE / "gone-used/debug", PRIVATE / "live-used/debug")

        removed = {finished["gone"], idle, *(live["live"][key] for key in ("deps", "fingerprint", "older"))}
        for folder in removed:
            self.assertFalse(folder.exists(), f"{folder}: {printed}")
        after = inventory(build)
        stays = {path: entry for path, entry in before.items()
                 if not any((build / path).is_relative_to(folder) for folder in removed)}
        self.assertEqual({path: after.get(path) for path in stays}, stays, printed)
        self.assertEqual(len(re.findall(r"^removed ", printed, re.M)), len(removed), printed)
        self.assertIn(f"kept {str(PRIVATE / 'gone-other')!r}: the reason {other!r} is in no approved kind", printed)
        self.assertEqual(printed.count("holds a lease"), 4, printed)
        self.assertEqual(len(re.findall(r"^kept '/build/proof/unit/(?:gone|live)-used[/'].*: pid \d+", printed, re.M)), 4, printed)
        self.assertEqual(printed.count("contents changed since the list was written"), 4, printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


def unit_profile(profile: Path) -> dict[str, Path]:
    """Write one profile folder with two crate folders and two build units of one name. Give them by name."""
    parts = {
        "old_crate": profile / "incremental" / "proof-0aaa",
        "newest_crate": profile / "incremental" / "proof-1bbb",
        "old_unit": profile / "build" / "proof" / "0123456789abcdef",
        "newest_unit": profile / "build" / "proof" / "fedcba9876543210",
    }
    for key, part in parts.items():
        (part / "out").mkdir(parents=True)
        _ = (part / "out" / "output").write_text(CANARY)
        at = NEW if key.startswith("newest") else OLD
        if key == "old_unit":
            # No unit holds this dependency now, so Cargo must build the old unit again in any case (List 6129).
            (part / "fingerprint").mkdir()
            _ = (part / "fingerprint" / "lib-proof").write_text("01" * 8)
            _ = (part / "fingerprint" / "lib-proof.json").write_text('{"deps": [[7, "gone", false, 404]]}')
        for path in (*part.rglob("*"), part):
            os.utime(path, (at, at))
    # A kind 2 session in the newest crate folder waits for the lease of its output.
    parts["session"] = parts["newest_crate"] / "s-a-1-svh"
    for name, at in (("s-a-1-svh", OLD), ("s-b-2-svh", NEW)):
        session = parts["newest_crate"] / name
        session.mkdir()
        _ = (session / "output").write_text(CANARY)
        for path in (session / "output", session):
            os.utime(path, (at, at))
    os.utime(parts["newest_crate"], (NEW, NEW))
    _ = (profile / ".cargo-lock").write_text("")
    return parts



class OutputOwnerTests(unittest.TestCase):
    def test_an_output_of_another_user_is_not_judged(self) -> None:
        """List 2901: the sweep can not remove parts of a CI runner output, so it walks none of them."""
        output = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = unit_profile(output / "debug")
        guard = cast(removal_guard.RemovalGuard, object())
        with (mock.patch.object(os, "geteuid", return_value=os.getuid() + 1),
              mock.patch.object(target_leftovers, "leftovers") as judge):
            parts, status = sweep.sweep_output_parts(output, removal_guard.ListMode.PRINT_ONLY, 0.0, guard,
                                                     removing=True)
        judge.assert_not_called()
        self.assertEqual(status, 0)
        self.assertEqual(parts.line(), f"sweep parts of {output}: not judged, owned by {pwd.getpwuid(os.getuid()).pw_name}")


class JudgedOutputTests(unittest.TestCase):
    """List 2901: the two-hour cleanup skips an output only while its last judgment holds."""

    output: Path = Path()
    crate: Path = Path()
    CUTOFF: ClassVar[float] = 500.0

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"LINT_SWEEP_STATE_DIR": str(base / "state")})))
        self.output = base / "live"
        self.crate = self.output / "debug/incremental/proof-0aaa"
        for path, at in ((self.crate, 1000), (self.crate.with_name("proof-1bbb"), 2000)):
            path.mkdir(parents=True)
            os.utime(path, (at, at))
        _ = (self.output / "debug/.cargo-lock").write_text("")

    def judgments(self, judged: judged_outputs.JudgedOutputs | None = None, *, cutoff: float = CUTOFF,
                  meanwhile: Callable[[], object] = lambda: None, refusal: Exception | None = None) -> int:
        """Run the parts step with the saved records, or with the given ones. Give the count of full judgments."""
        real = target_leftovers.judge

        def judge(target: Path, at: float) -> target_leftovers.Judgment | str:
            found = real(target, at)
            _ = meanwhile()
            return found

        records = judged_outputs.JudgedOutputs.read() if judged is None else judged
        refused = refusal or removal_guard.Refused(removal_guard.RefusalReason.UNAPPROVED_UNIT)
        guard = mock.Mock(check_part=mock.Mock(side_effect=refused))
        with (mock.patch.object(target_leftovers, "judge", side_effect=judge) as called,
              mock.patch.object(removal_guard, "read", return_value=guard),
              redirect_stdout(io.StringIO()) as printed):
            _ = sweep.sweep_leftover_parts((self.output,), removal_guard.ListMode.PRINT_ONLY, cutoff, removing=False,
                                           judged=records)
        sweep.save_judged_outputs(records, (self.output,))
        self.assertEqual("1 of 1 outputs have no change since their last judgment" in printed.getvalue(),
                         called.call_count == 0)
        return called.call_count

    def test_a_missing_record_means_a_full_judgment_and_a_saved_one_skips(self) -> None:
        self.assertEqual([self.judgments() for _ in range(3)], [1, 0, 0])
        judged_outputs.record_path().unlink()
        self.assertEqual(self.judgments(), 1)

    def test_an_output_with_no_cargo_folder_has_its_own_count(self) -> None:
        plain = self.output.with_name("plain")
        (plain / "notes").mkdir(parents=True)
        records = judged_outputs.JudgedOutputs()
        for skipped in (0, 1):
            records.no_cargo = 0
            with (mock.patch.object(removal_guard, "read"), redirect_stdout(io.StringIO()) as printed):
                _ = sweep.sweep_leftover_parts((self.output, plain), removal_guard.ListMode.PRINT_ONLY, self.CUTOFF,
                                               removing=False, judged=records)
            self.assertEqual((records.skipped, records.no_cargo), (skipped, 1))
        self.assertEqual(printed.getvalue(), "sweep parts: 1 of 1 outputs have no change since their last judgment; "
                                             + "1 outputs have no Cargo folder\n")

    def test_a_damaged_record_means_a_full_judgment(self) -> None:
        self.assertEqual(self.judgments(), 1)
        saved = judged_outputs.record_path().read_text()
        folders = target_leftovers.folder_times(self.output)
        self.assertIn(folders, saved)
        entries: tuple[object, ...] = (None, [], [folders], [folders, "1"], [folders, True], [1, None], [folders, None, 1])
        damaged = [json.dumps({"version": judged_outputs.RULE_VERSION, "outputs": {str(self.output): entry}})
                   for entry in entries]
        for text in ("", "{", "[]", "\x00", saved[:-9], *damaged):
            with self.subTest(text):
                _ = judged_outputs.record_path().write_text(text)
                self.assertEqual(self.judgments(), 1)

    def test_an_older_record_means_a_full_judgment(self) -> None:
        self.assertEqual(self.judgments(), 1)
        with mock.patch.object(judged_outputs, "RULE_VERSION", judged_outputs.RULE_VERSION + 1):
            self.assertEqual(self.judgments(), 1)
        self.assertEqual(self.judgments(), 1)
        # A build after the record changes the output.
        (self.crate / "s-a-1-svh").mkdir()
        self.assertEqual([self.judgments(), self.judgments()], [1, 0])

    def test_a_build_during_the_judgment_leaves_no_record_that_hides_it(self) -> None:
        unit = self.output / "debug/build/proof/0123456789abcdef"
        self.assertEqual(self.judgments(meanwhile=lambda: unit.mkdir(parents=True)), 1)
        self.assertEqual([self.judgments(), self.judgments()], [1, 0])

    def test_a_part_that_becomes_old_ends_the_skip(self) -> None:
        self.assertEqual([self.judgments(cutoff=at) for at in (500, 1000, 1001)], [1, 0, 1])

    def test_only_a_judgment_with_no_open_part_makes_a_record(self) -> None:
        """A part that a build or a failed read keeps can go in the next run, so its output is judged again."""
        self.assertEqual([self.judgments(cutoff=1500, refusal=OSError("changed")) for _ in range(2)], [1, 1])
        with (self.output / "debug/.cargo-lock").open() as cargo:
            fcntl.flock(cargo, fcntl.LOCK_EX)
            self.assertEqual([self.judgments() for _ in range(2)], [1, 1])
        # No build lifts a refusal of the unit name.
        self.assertEqual([self.judgments(cutoff=1500) for _ in range(2)], [1, 0])

    def test_the_daily_cleanup_ignores_the_records_and_writes_them_new(self) -> None:
        self.assertEqual([self.judgments(), self.judgments()], [1, 0])
        gone = self.output.with_name("gone")
        records = judged_outputs.JudgedOutputs.read()
        records.save(gone, "0" * 64, None)
        with mock.patch.object(sweep, "sweep_unused_folders", return_value=0) as daily:
            self.assertEqual(sweep.sweep_unused_folders_all_machines(), 0)
            self.assertEqual(sweep.main(["--unused-folders"]), 0)
        self.assertEqual([call.kwargs["judge_all"] for call in daily.call_args_list], [True, False])

        given: list[int] = []

        def parts(_outputs: Sequence[Path], _plan: object, _cutoff: float, *, removing: bool,
                  judged: judged_outputs.JudgedOutputs) -> tuple[int, int]:
            self.assertFalse(removing)
            given.append(len(judged.records))
            return 0, 0

        base = self.output.parent
        environment = {**config_environment(base), "HOME": str(base), "LINT_SWEEP_STATE_DIR": str(base / "state")}
        for judge_all in (False, True):
            records.publish(None)
            self.assertEqual(set(judged_outputs.JudgedOutputs.read().records), {self.output, gone})
            with (mock.patch.object(build_folders, "build_root", return_value=base / "missing"),
                  mock.patch.object(sweep, "finished_worktree_rows", return_value=[]),
                  mock.patch.object(retired_units, "free_names",
                                    return_value=retired_units.CleanupNames(frozenset(), ())),
                  mock.patch.object(session_sweep, "session_rows", return_value=session_sweep.SessionRows()),
                  mock.patch.object(sweep, "sweep_leftover_parts", side_effect=parts),
                  mock.patch.dict(os.environ, environment),
                  redirect_stdout(io.StringIO())):
                _ = write_config_fixture(conf.path("build_folders"), "removal.mode=report\n")
                self.assertEqual(sweep.assess_unused_folders(
                    False, 1, finished_output.ALL_SWEEP_FOLDERS, sweep.SweepNotices(), judge_all=judge_all), 0)
            # A full sweep keeps only the records of the outputs that it judges.
            self.assertEqual(judged_outputs.JudgedOutputs.read().records, {})
        self.assertEqual(given, [2, 0])
        self.assertEqual(self.judgments(judged_outputs.JudgedOutputs()), 1)
        self.assertEqual(set(judged_outputs.JudgedOutputs.read().records), {self.output})


class ProfileUsesTests(unittest.TestCase):
    def test_a_removal_list_run_scans_each_profile_once(self) -> None:
        known = tmp_sweep.ProcessUsesKnown([])
        token = sweep.PROFILE_USES.set({})
        self.addCleanup(sweep.PROFILE_USES.reset, token)
        with mock.patch.object(finished_output, "user_process_uses", return_value=known) as scan:
            for profile in (Path("/build/a/debug"), Path("/build/a/debug"), Path("/build/b/debug")):
                self.assertIs(sweep.profile_uses(profile), known)
        self.assertEqual([call.args for call in scan.call_args_list], [("/build/a/debug",), ("/build/b/debug",)])


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class OldUnitProofTests(unittest.TestCase):
    """List 2828: kind 3 removes an unused crate folder or unit under the Cargo locks; the newest of each name stays."""

    def run_sweep(self, mode: str, *, proved: bool, withdraw: tuple[removal_approval.RemovalKind, ...] = (),
                  ) -> tuple[RemovalSandbox, dict[str, Path], dict[str, Path], str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-old-unit-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.withdraw(*withdraw)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        for name in ("live", "held", "copied"):
            sandbox.host_path(sandbox.home / "worktrees/proof/unit" / name).mkdir(parents=True)
        live = unit_profile(build / "proof/unit/live/debug")
        held = unit_profile(build / "proof/unit/held/debug")
        copied = unit_profile(build / "proof/unit/copied/debug")
        (build / "proof/unit/copied/target/package/verify-lint-copy").mkdir(parents=True)
        if proved:
            sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        with ExitStack() as locks:
            # A merge copy holds the lease of its output for most of each day; kind 3 does not wait for it.
            lease = locks.enter_context((build / "proof/unit/live.lock").open("w"))
            fcntl.flock(lease, fcntl.LOCK_EX)
            # A build in another process namespace holds this Cargo lock.
            cargo = locks.enter_context((held["old_unit"].parents[2] / ".cargo-lock").open())
            fcntl.flock(cargo, fcntl.LOCK_EX)
            result = sandbox.python("-c", LEFTOVER_PROOF, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        unused = {PRIVATE / "live/debug/incremental/proof-0aaa", PRIVATE / "live/debug/build/proof/0123456789abcdef"}
        session = PRIVATE / "live/debug/incremental/proof-1bbb/s-a-1-svh"
        lists = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        listed = {row.path: row.reason for path in lists
                  for row in map(removal_guard.ListedEntry.parse, path.read_text().splitlines())}
        self.assertEqual(set(listed), {*unused, session}, printed)
        for path in unused:
            self.assertTrue(listed[path].startswith("kind 3: "), listed[path])
        self.assertTrue(listed[session].startswith("kind 2: "), listed[session])
        # One line for each output, not one for each row (List 2901).
        self.assertEqual(printed.count("sweep parts of "), 2, printed)
        self.assertEqual(printed.count(f"sweep parts of {PRIVATE / 'live'}: 3 listed ("), 1, printed)
        self.assertRegex(printed, rf"(?m)^sweep parts of {PRIVATE / 'copied'}: 0 listed \([^)]+\); "
                                  + f"kept 1: {finished_output.LINT_COPY_REASON}$")
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for key in ("newest_crate", "newest_unit"):
            self.assertEqual((live[key] / "out/output").read_text(), CANARY, key)
        for key, path in (*held.items(), *copied.items()):
            self.assertTrue(path.is_dir(), key)
        self.assertEqual((live["session"] / "output").read_text(), CANARY)
        return sandbox, live, held, printed

    def test_report_mode_lists_the_unused_members_and_removes_nothing(self) -> None:
        _, live, _, printed = self.run_sweep("report", proved=True)
        self.assertNotIn("removed ", printed)
        for key in ("old_crate", "old_unit"):
            self.assertEqual((live[key] / "out/output").read_text(), CANARY, key)

    def test_remove_mode_without_the_proof_record_removes_nothing(self) -> None:
        _, live, _, printed = self.run_sweep("remove", proved=False)
        self.assertIn(", 0 removed (", printed)
        for key in ("old_crate", "old_unit"):
            self.assertEqual((live[key] / "out/output").read_text(), CANARY, key)
        self.assertIn("; kept 2: kind 3 rows wait for the old-unit proof record", printed)

    def test_remove_mode_with_the_proof_record_removes_the_unused_members_under_a_held_lease(self) -> None:
        sandbox, live, _, printed = self.run_sweep("remove", proved=True)
        for key in ("old_crate", "old_unit"):
            self.assertFalse(live[key].exists(), f"{key}: {printed}")
        # The same held lease keeps the kind 2 session.
        line = (rf"^sweep parts of {re.escape(str(PRIVATE / 'live'))}: 3 listed \([^)]+\), 2 removed \([^)]+\), "
                r"longest Cargo lock hold \d+\.\d\d s \((?:names|checks|rename) \d+\.\d\d s\); "
                r"kept 1: the folder or a child holds a lease$")
        self.assertEqual(len(re.findall(line, printed, re.M)), 1, printed)
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertEqual(records.count('"leftover part"'), 2, records)

    def test_a_proved_kind_without_its_approval_removes_nothing(self) -> None:
        """List 2828: a proof record alone does not start a kind."""
        _, live, _, printed = self.run_sweep("remove", proved=True, withdraw=(removal_approval.RemovalKind.OLD_UNIT,))
        self.assertIn(", 0 removed (", printed)
        for key in ("old_crate", "old_unit"):
            self.assertEqual((live[key] / "out/output").read_text(), CANARY, key)
        self.assertIn("; kept 2: old-unit (old build parts) waits for nate's approval", printed)

    def test_each_output_is_listed_and_cleared_before_the_next_output_is_judged(self) -> None:
        """List 2901: the list holds the rows of an output before their removal, and the next output is judged after it."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-old-unit-order-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        build = sandbox.host_path(Path("/build"))
        for name in ("first", "second"):
            sandbox.host_path(sandbox.home / "worktrees/proof/unit" / name).mkdir(parents=True)
            _ = unit_profile(build / f"proof/unit/{name}/debug")
        sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        result = sandbox.python("-c", LEFTOVER_PROOF, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        lists = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        rows = [row for path in lists for row in map(removal_guard.ListedEntry.parse, path.read_text().splitlines())]
        trims = [cast(dict[str, object], json.loads(line))
                 for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl")
                 for line in path.read_text().splitlines()]
        removed = {Path(str(trim["folder"])): int(str(trim["id"]).rpartition("-")[2])
                   for trim in trims if trim.get("cause") == "leftover part"}
        self.assertEqual(set(removed), {row.path for row in rows}, printed)
        outputs = sorted({row.anchor for row in rows}, key=lambda output: min(
            row.assessed_ns for row in rows if row.anchor == output))
        self.assertEqual(set(outputs), {PRIVATE / "first", PRIVATE / "second"}, printed)
        for output in outputs:
            self.assertEqual(sum(row.anchor == output for row in rows), 3, printed)
            self.assertIn(f"sweep parts of {output}: 3 listed (", printed)
        first = [row for row in rows if row.anchor == outputs[0]]
        second = [row for row in rows if row.anchor == outputs[1]]
        # Each row is judged and listed before its removal.
        for row in rows:
            self.assertLess(row.assessed_ns, removed[row.path], row.path)
        # The second output is judged only after each part of the first one is gone.
        self.assertLess(max(removed[row.path] for row in first), min(row.assessed_ns for row in second), printed)
        self.assertEqual(len(re.findall(r"^sweep parts of ", printed, re.M)), 2, printed)

    def run_one_output(self, script: str, *extra: str, prepare: Callable[[dict[str, Path]], None] = lambda _live: None,
                       ) -> tuple[RemovalSandbox, dict[str, Path], list[str], str]:
        """Run the sweep in remove mode with the proof record on one output, with no held lease. Give its list rows."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-old-unit-stop-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/live").mkdir(parents=True)
        live = unit_profile(sandbox.host_path(Path("/build")) / "proof/unit/live/debug")
        sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        prepare(live)
        result = sandbox.python("-c", script, str(LINUX_CHECKOUT), *extra)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        lists = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        rows = [str(row.path) for path in lists for row in map(removal_guard.ListedEntry.parse, path.read_text().splitlines())]
        self.assertEqual(len(rows), 3, printed)
        # One line for the output; no line for a row.
        self.assertEqual(len(re.findall(r"^sweep parts of ", printed, re.M)), 1, printed)
        self.assertNotIn("(kept ", printed)
        return sandbox, live, rows, printed

    def removed_parts(self, sandbox: RemovalSandbox) -> list[str]:
        records = (cast(dict[str, object], json.loads(line))
                   for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl")
                   for line in path.read_text().splitlines())
        return [str(record["folder"]) for record in records if record.get("cause") == "leftover part"]

    def intact(self, live: dict[str, Path]) -> list[str]:
        """Give the listed parts that still hold their whole content."""
        files = {"old_crate": live["old_crate"] / "out/output", "old_unit": live["old_unit"] / "out/output",
                 "session": live["session"] / "output"}
        return [key for key, path in files.items() if path.is_file()]

    def test_a_held_publication_name_ends_the_output_at_its_first_row(self) -> None:
        """List 2901: one held name made 800 tries and 800 lines; now the first try ends the output."""
        sandbox, live, _, printed = self.run_one_output(HELD_NAME_PROOF, str(PRIVATE / "live"))
        line = (rf"^sweep parts of {re.escape(str(PRIVATE / 'live'))}: 3 listed \([^)]+\), 0 removed \([^)]+\), "
                r"longest Cargo lock hold \d+\.\d\d s \((?:names|checks) \d+\.\d\d s\); stopped at row 1 of 3: .*the staff publication name is held; held by pid \d+ \(exclusive\)")
        self.assertEqual(len(re.findall(line, printed, re.M)), 1, printed)
        self.assertEqual(sorted(self.intact(live)), ["old_crate", "old_unit", "session"], printed)
        self.assertEqual(self.removed_parts(sandbox), [], printed)

    def test_a_refused_write_ends_the_output_at_its_first_row(self) -> None:
        """List 2901: a part that the sweep user can not change ends its output, with one line."""
        def read_only(live: dict[str, Path]) -> None:
            for key in ("old_crate", "old_unit", "session"):
                live[key].chmod(0o555)
                self.addCleanup(live[key].chmod, 0o755)

        _, live, _, printed = self.run_one_output(LEFTOVER_PROOF, prepare=read_only)
        line = (rf"^sweep parts of {re.escape(str(PRIVATE / 'live'))}: 3 listed \([^)]+\), 0 removed \([^)]+\), "
                r"longest Cargo lock hold \d+\.\d\d s \((?:names|checks|rename|delete) \d+\.\d\d s\); stopped at row 1 of 3: \[Errno 13\] Permission denied")
        self.assertEqual(len(re.findall(line, printed, re.M)), 1, printed)
        # The first row can lose the files below its read-only folder; the other two rows are not tried.
        self.assertGreaterEqual(len(self.intact(live)), 2, printed)

    def test_a_lint_copy_that_comes_after_the_list_keeps_each_part(self) -> None:
        sandbox, live, _, printed = self.run_one_output(LATE_LINT_COPY_PROOF)
        self.assertRegex(printed, rf"(?m)^sweep parts of {PRIVATE / 'live'}: 3 listed \([^)]+\), 0 removed \([^)]+\); "
                                  + f"kept 3: {finished_output.LINT_COPY_REASON}$")
        self.assertEqual(sorted(self.intact(live)), ["old_crate", "old_unit", "session"], printed)
        self.assertEqual(self.removed_parts(sandbox), [], printed)

    def test_a_stop_signal_finishes_the_part_in_work_and_stops(self) -> None:
        """List 2901: SIGTERM ends the sweep after the part in work, with its record, its line and the list."""
        sandbox, live, rows, printed = self.run_one_output(SIGNAL_PROOF)
        line = (rf"^sweep parts of {re.escape(str(PRIVATE / 'live'))}: 3 listed \([^)]+\), 1 removed \([^)]+\)"
                r".*; stopped at row 1 of 3: a stop signal$")
        self.assertEqual(len(re.findall(line, printed, re.M)), 1, printed)
        self.assertIn("stopped by a signal after 1 outputs", printed)
        self.assertRegex(printed, r"(?m)^sweep steps: judge \d+\.\d s, worktrees \d+\.\d s, first marks \d+\.\d s, .*parts \d+\.\d s$")
        removed = self.removed_parts(sandbox)
        self.assertEqual(len(removed), 1, printed)
        self.assertIn(removed[0], rows)
        self.assertEqual(len(self.intact(live)), 2, printed)

    def test_a_saved_record_can_only_delay_a_removal(self) -> None:
        """List 2901: a wrong record removes nothing, and the daily sweep then removes the parts that it hid."""
        sandbox, live, rows, printed = self.run_one_output(WRONG_RECORD_PROOF, str(PRIVATE / "live"))
        skipped, _, daily = printed.partition("the two-hour sweep removed nothing\n")
        self.assertIn("sweep parts: 1 of 1 outputs have no change since their last judgment\n", skipped)
        self.assertNotIn("have no change since", daily)
        self.assertEqual(self.intact(live), [], printed)
        self.assertEqual(sorted(self.removed_parts(sandbox)), sorted(rows), printed)
        for key in ("newest_crate", "newest_unit"):
            self.assertEqual((live[key] / "out/output").read_text(), CANARY, key)

    def test_a_part_that_changes_after_the_check_and_before_the_lock_stays(self) -> None:
        """List 2901: the rule reads before the Cargo lock, so a change until the lock keeps the part for the next run."""
        sandbox, live, _, printed = self.run_one_output(CHANGED_AFTER_CHECK_PROOF)
        self.assertIn("; kept 2: a build changed the part, a sibling or a Cargo record after the check", printed)
        self.assertEqual([key for key in self.intact(live) if key != "session"], ["old_crate", "old_unit"], printed)
        self.assertEqual(list(sandbox.host_path(PRIVATE).glob(".removing-*")), [], printed)
        self.assertFalse([path for path in self.removed_parts(sandbox) if not Path(path).name.startswith("s-")], printed)

    def test_each_kind_needs_its_own_approval(self) -> None:
        """The old-unit approval removes kind 3 rows; the kind 2 row waits for the build-output approval."""
        _, live, _, printed = self.run_sweep("remove", proved=True,
                                             withdraw=(removal_approval.RemovalKind.BUILD_OUTPUT,))
        for key in ("old_crate", "old_unit"):
            self.assertFalse(live[key].exists(), f"{key}: {printed}")
        self.assertIn("; kept 1: build-output (old build output on the build disk) waits for nate's approval", printed)
        self.assertEqual((live["session"] / "output").read_text(), CANARY)


# The sweep removes three parts of one output. The case names the event that this program adds.
PART_STAGE_PROOF = """
import errno
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.buildlog import record
from scripts.lib import build_folders, target_leftovers
from scripts.lint import sweep

output, case = Path(sys.argv[2]), sys.argv[3]
python = sys.argv[1] + "/scripts/lib/py"
done, stages = [], set()
trim, rename, publish = record.sweep_trim, build_folders.rename_exclusive, build_folders._publish_lease
make_stage, member_times = build_folders.removal_stage, target_leftovers.member_times
move_errors = [errno.EXDEV, errno.EACCES, errno.ENOSPC]
NAME_USER = '''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders
try:
    with build_folders.hold_path_changes([Path(sys.argv[2])]):
        print("gets the name")
except BlockingIOError:
    print("waits")'''


def other_build(lock=output / "debug/.cargo-lock"):
    result = subprocess.run(["flock", "--exclusive", "--nonblock", str(lock), "true"])
    return "gets the lock" if result.returncode == 0 else "waits"


def first():
    done.append(case)
    return len(done) == 1


def event(name, args):
    if name == "os.remove" and args[0] == "output":
        if case == "stop-in-delete":
            os.kill(os.getpid(), signal.SIGKILL)
        if case == "failed-start" and first():
            raise OSError(errno.EIO, "the disk failed")
        if case == "output-goes" and first():
            output.rename(output.with_name("gone"))
            shutil.rmtree(output.with_name("gone"))
        if case == "delete":
            print("during the delete a build", other_build(), "and the lease user", other_build(output.with_name("live.lock")))
            if first():
                view = subprocess.run([python, sys.argv[1] + "/scripts/lib/build_folders.py", "unfinished-removals"],
                                      capture_output=True, text=True)
                print("a second sweep:", view.stdout.splitlines()[0])
    if name == "os.rmdir" and args[0] == "out" and case == "failed-delete" and first():
        raise OSError(errno.EIO, "the disk failed")


def record_row(*args):
    if case == "log" and not done:
        done.append(args)
        print("a build during the log write:", other_build())
    stages.update(path.name for path in output.parent.glob(".removing-*") if path.is_dir())
    return trim(*args)


def rename_part(*args):
    if case == "stop-before-rename":
        os.kill(os.getpid(), signal.SIGKILL)
    if case == "no-move" and move_errors:
        raise OSError(move_errors.pop(0), "the part cannot move")
    if case == "no-way-back" and args[1] == "0":
        raise FileExistsError(errno.EEXIST, "the old name is used again")
    if case in ("swapped", "no-way-back") and first():
        os.rename(args[1], "aside", src_dir_fd=args[0], dst_dir_fd=args[0])
        os.mkdir(args[1], dir_fd=args[0])
    rename(*args)
    if case == "stop-after-rename":
        os.kill(os.getpid(), signal.SIGKILL)


def publish_lease(path, *args):
    if case == "delete" and path.name.startswith(".removing-"):
        other = subprocess.run([python, "-c", NAME_USER, sys.argv[1], str(output)], capture_output=True, text=True)
        print("between the rename and the delete a name user", other.stdout or other.stderr, end="")
    if case == "no-lease" and path.name.startswith(".removing-"):
        raise OSError(errno.ENOSPC, "the disk is full")
    return publish(path, *args)


def open_stage(*args):
    if case == "full-disk":
        raise OSError(errno.ENOSPC, "the disk is full", str(build_folders.removal_stage_path(output)))
    if case == "name-held" and first():
        raise BlockingIOError("another program holds the name")
    return make_stage(*args)


def slow_times(path):
    if case == "slow-check" and not done and other_build() == "waits":
        done.append(path)
        time.sleep(1.5)
        return "changed"
    return member_times(path)


sys.addaudithook(event)
with (patch.object(record, "sweep_trim", record_row), patch.object(build_folders, "rename_exclusive", rename_part),
      patch.object(build_folders, "_publish_lease", publish_lease), patch.object(build_folders, "removal_stage", open_stage),
      patch.object(target_leftovers, "member_times", slow_times)):
    status = sweep.main(["--unused-folders"])
print("stages:", len(stages), "errors not used:", len(move_errors))
raise SystemExit(status)
"""
PART_PLACE_PROOF = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders

for unit in sys.argv[3:]:
    with build_folders.removal_stage(Path(sys.argv[2]) / unit / "live") as stage:
        print(unit, "in place" if stage is None else "stage")
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class PartStageProofTests(unittest.TestCase):
    """List 6305: a part leaves its output with one rename under the Cargo lock. Its delete and its log row come after."""

    def run_case(self, case: str) -> tuple[RemovalSandbox, dict[str, int], subprocess.CompletedProcess[str]]:
        """Run one sweep with three parts to remove. Give the size of each part by its path."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-part-stage-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/live").mkdir(parents=True)
        build = sandbox.host_path(sandbox.build)
        live = unit_profile(build / "proof/unit/live/debug")
        (build / "proof/unit/live.lock").touch()
        sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        sizes = {str(sandbox.build / live[key].relative_to(build)):
                 sum(path.lstat().st_blocks * 512 for path in live[key].rglob("*") if path.is_file())
                 for key in ("old_crate", "old_unit", "session")}
        result = sandbox.python("-c", PART_STAGE_PROOF, str(LINUX_CHECKOUT), str(PRIVATE / "live"), case)
        return sandbox, sizes, result

    def rows(self, sandbox: RemovalSandbox) -> list[tuple[str, int, str]]:
        """Give the path, the bytes and the extent of each part removal in the build log."""
        records = (cast(dict[str, object], json.loads(line))
                   for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl")
                   for line in path.read_text().splitlines())
        return sorted((str(record["folder"]), cast(int, record["bytes_freed"]), str(record["extent"]))
                      for record in records if record.get("cause") == "leftover part")

    def stage_files(self, sandbox: RemovalSandbox) -> list[Path]:
        return sorted(sandbox.host_path(sandbox.build).glob("proof/unit/.removing-*"))

    def assert_next_sweep_ends_the_stage(self, sandbox: RemovalSandbox) -> None:
        [stage] = [path for path in self.stage_files(sandbox) if path.is_dir()]
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"removed {str(PRIVATE / stage.name)!r}: a removal of this folder started and did not end",
                      result.stdout)
        self.assertEqual(self.stage_files(sandbox), [], result.stdout)

    def assert_next_sweep_lists_the_stage(self, sandbox: RemovalSandbox) -> None:
        """The next sweep keeps the stage with all its content and gives a person one row."""
        [stage] = [path for path in self.stage_files(sandbox) if path.is_dir()]
        before = inventory(stage)
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"kept {str(PRIVATE / stage.name)!r}: the stage has no lease\n", result.stdout)
        self.assertEqual(inventory(stage), before)
        [listing] = cast(list[str], re.findall(r"^removal list: (.+)$", result.stdout, re.M))
        rows = map(removal_guard.ListedEntry.parse, sandbox.host_path(Path(listing)).read_text().splitlines())
        self.assertEqual([row.reason for row in rows if row.path == PRIVATE / stage.name], [sweep.UNPROVED_STAGE_REASON])

    def assert_all_removed(self, sandbox: RemovalSandbox, sizes: dict[str, int],
                           result: subprocess.CompletedProcess[str]) -> None:
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual(self.rows(sandbox), sorted((path, size, "whole") for path, size in sizes.items()), printed)
        self.assertEqual([path for path in sizes if sandbox.host_path(Path(path)).exists()], [], printed)
        self.assertEqual(self.stage_files(sandbox), [], printed)

    def test_a_build_gets_the_cargo_lock_during_the_delete(self) -> None:
        sandbox, sizes, result = self.run_case("delete")
        self.assert_all_removed(sandbox, sizes, result)
        # The third part is of kind 2, so its removal also held the lease of the output.
        self.assertEqual(result.stdout.count("during the delete a build gets the lock and the lease user gets the lock\n"), 3,
                         result.stdout)
        # One hold of the names spans the rename and the delete, so no other program can stop the delete between them.
        self.assertEqual(result.stdout.count("between the rename and the delete a name user waits\n"), 3, result.stdout)
        self.assertRegex(result.stdout, r"(?m)^a second sweep: .* stays: a program holds the lock of the stage$")

    def test_a_build_gets_the_cargo_lock_during_the_log_write(self) -> None:
        sandbox, sizes, result = self.run_case("log")
        self.assert_all_removed(sandbox, sizes, result)
        self.assertIn("a build during the log write: gets the lock\n", result.stdout)

    def test_the_parts_of_one_output_use_one_stage(self) -> None:
        sandbox, sizes, result = self.run_case("all")
        self.assert_all_removed(sandbox, sizes, result)
        self.assertIn("stages: 1 ", result.stdout)
        self.assertRegex(result.stdout, r", 3 removed \([^)]+\), longest Cargo lock hold \d+\.\d\d s "
                                        + r"\((?:names|checks|rename) \d+\.\d\d s\)\n")

    def test_the_next_sweep_ends_a_delete_that_stopped(self) -> None:
        sandbox, sizes, result = self.run_case("stop-in-delete")
        self.assertEqual(result.returncode, 128 + signal.SIGKILL, result.stdout + result.stderr)
        self.assertEqual(sum(sandbox.host_path(Path(path)).exists() for path in sizes), 2)
        [stage] = [path for path in self.stage_files(sandbox) if path.is_dir()]
        self.assertEqual([path.name for path in stage.iterdir()], ["0"])
        self.assertEqual(len(self.stage_files(sandbox)), 3)
        self.assert_next_sweep_ends_the_stage(sandbox)

    def test_the_next_sweep_ends_a_removal_that_stopped_before_the_rename(self) -> None:
        sandbox, sizes, result = self.run_case("stop-before-rename")
        self.assertEqual(result.returncode, 128 + signal.SIGKILL, result.stdout + result.stderr)
        self.assertTrue(all(sandbox.host_path(Path(path)).exists() for path in sizes))
        self.assertEqual(len(self.stage_files(sandbox)), 2)
        self.assert_next_sweep_ends_the_stage(sandbox)

    def test_an_entry_without_its_check_after_the_rename_goes_to_a_person(self) -> None:
        sandbox, sizes, result = self.run_case("stop-after-rename")
        self.assertEqual(result.returncode, 128 + signal.SIGKILL, result.stdout + result.stderr)
        self.assertEqual(sum(sandbox.host_path(Path(path)).exists() for path in sizes), 2)
        self.assert_next_sweep_lists_the_stage(sandbox)

    def test_another_entry_that_cannot_go_back_goes_to_a_person(self) -> None:
        sandbox, sizes, result = self.run_case("no-way-back")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        # The other parts use a new stage.
        self.assertEqual(len(self.rows(sandbox)), 2, printed)
        [moved] = sizes.keys() - {path for path, _, _ in self.rows(sandbox)}
        [stage] = [path for path in self.stage_files(sandbox) if path.is_dir()]
        self.assertIn(f"; in a stage 1: the entry from {moved} is in {PRIVATE / stage.name / '0'}: [Errno {errno.EEXIST}]",
                      result.stdout)
        self.assert_next_sweep_lists_the_stage(sandbox)

    def test_a_delete_that_does_not_start_gives_the_place_of_the_part(self) -> None:
        sandbox, sizes, result = self.run_case("failed-start")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        [moved] = sizes.keys() - {path for path, _, _ in self.rows(sandbox)}
        [stage] = [path for path in self.stage_files(sandbox) if path.is_dir()]
        self.assertIn(f"; in a stage 1: the entry from {moved} is in {PRIVATE / stage.name / '0'}: [Errno {errno.EIO}]",
                      result.stdout)
        self.assertNotIn("; kept ", result.stdout)
        self.assert_next_sweep_ends_the_stage(sandbox)

    def test_one_held_name_affects_only_one_part(self) -> None:
        sandbox, sizes, result = self.run_case("name-held")
        self.assert_all_removed(sandbox, sizes, result)
        self.assertIn("another program holds the name", result.stderr)
        self.assertIn("stages: 1 ", result.stdout)

    def test_the_hold_of_a_part_that_stays_counts(self) -> None:
        sandbox, _, result = self.run_case("slow-check")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual(len(self.rows(sandbox)), 2, printed)
        line = r"longest Cargo lock hold (\d+\.\d\d) s \(checks (\d+\.\d\d) s\); kept 1: a build changed the part"
        [(hold, step)] = cast(list[tuple[str, str]], re.findall(line, result.stdout))
        self.assertGreaterEqual(float(hold), float(step), printed)
        self.assertGreaterEqual(float(step), 1.5, printed)

    def test_a_part_goes_in_place_when_the_rename_fails(self) -> None:
        sandbox, sizes, result = self.run_case("no-move")
        self.assert_all_removed(sandbox, sizes, result)
        self.assertIn("stages: 1 errors not used: 0\n", result.stdout)

    def test_a_full_disk_without_the_lease_does_not_stop_the_delete(self) -> None:
        sandbox, sizes, result = self.run_case("no-lease")
        self.assert_all_removed(sandbox, sizes, result)

    def test_a_failed_delete_keeps_the_stage_for_the_next_sweep(self) -> None:
        sandbox, sizes, result = self.run_case("failed-delete")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        rows = self.rows(sandbox)
        self.assertEqual([path for path, _, _ in rows], sorted(sizes), printed)
        self.assertEqual(sorted(extent for _, _, extent in rows), ["partial", "whole", "whole"], printed)
        self.assertIn("; in a stage 1: the entry from ", result.stdout)
        self.assertEqual([path for path in sizes if sandbox.host_path(Path(path)).exists()], [], printed)
        self.assertEqual(len(self.stage_files(sandbox)), 3, printed)
        self.assert_next_sweep_ends_the_stage(sandbox)

    def test_a_part_goes_in_place_when_the_disk_has_no_space_for_a_stage(self) -> None:
        sandbox, sizes, result = self.run_case("full-disk")
        self.assert_all_removed(sandbox, sizes, result)
        self.assertIn(f"no removal stage beside {PRIVATE / 'live'}: [Errno {errno.ENOSPC}] the disk is full", result.stderr)
        # Each part tries again with a new stage name, but the output gets one line.
        self.assertEqual(result.stderr.count("no removal stage beside"), 1, result.stderr)
        self.assertRegex(result.stdout, r"longest Cargo lock hold \d+\.\d\d s \((?:names|checks|delete) \d+\.\d\d s\)")

    def test_a_folder_that_took_the_place_of_the_part_goes_back(self) -> None:
        sandbox, sizes, result = self.run_case("swapped")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        [kept] = [path for path in sizes if sandbox.host_path(Path(path)).exists()]
        self.assertEqual({path for path, _, _ in self.rows(sandbox)}, sizes.keys() - {kept}, printed)
        self.assertIn("; kept 1: removal did not complete\n", result.stdout)
        self.assertEqual(self.stage_files(sandbox), [], printed)

    def test_the_removal_of_the_output_does_not_stop_the_delete(self) -> None:
        sandbox, _, result = self.run_case("output-goes")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual([extent for _, _, extent in self.rows(sandbox)], ["whole"], printed)
        self.assertIn(", 1 removed (", result.stdout)
        self.assertEqual(self.stage_files(sandbox), [], printed)

    def test_only_a_folder_that_the_sweep_searches_gets_a_stage(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-part-place-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        units = ("unit", "ci", "main", "p-0a1b2c3d")
        for unit in units:
            sandbox.host_path(sandbox.build / "proof" / unit / "live").mkdir(parents=True)
        result = sandbox.python("-c", PART_PLACE_PROOF, str(LINUX_CHECKOUT), str(sandbox.build / "proof"), *units)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["unit stage", "ci in place", "main in place", "p-0a1b2c3d in place"], result.stderr)


# Verify allocates each folder. A checkout below rust/proof has a repository name. A checkout below plain has none.
VERIFY_ALLOCATE = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.direct import verify_target

for name in sys.argv[2:]:
    checkout = Path.home() / name
    checkout.mkdir(parents=True)
    # Process 1 is alive in each sandbox. No sandbox can have a process with the other number.
    owner = 1 if checkout.name == "owner" else 2**22
    print(verify_target.allocate_output(checkout, Path("/build"), owner))
"""
VERIFY_PROOF = """
from pathlib import Path
import subprocess
import sys

checkout, hold, used = sys.argv[1:]
holder = subprocess.Popen([sys.executable, "-c", hold, used], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert holder.stdin is not None and holder.stdout is not None
assert holder.stdout.readline() == "ready\\n"
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
holder.stdin.close()
_ = holder.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class VerifyOutputProofTests(unittest.TestCase):
    """Only the idle-worktree-output kind removes a Verify output: whole and unused. No kind removes a part of one."""

    CHECKOUTS: ClassVar[dict[str, str]] = {
        "free": "rust/proof/free", "plain": "plain/free", "recent": "rust/proof/recent", "lease": "rust/proof/lease",
        "cargo": "rust/proof/cargo", "process": "rust/proof/process", "unmarked": "rust/proof/unmarked",
        "owner": "rust/proof/owner", "berth": "rust/proof/berth",
    }
    FREE: ClassVar[frozenset[str]] = frozenset({"free", "plain"})

    def run_sweep(self, mode: str, *, proved: bool = True, withdraw: tuple[removal_approval.RemovalKind, ...] = (),
                  ) -> tuple[RemovalSandbox, dict[str, Path], str]:
        """Run the sweep on Verify outputs. Check that each folder except the free ones stays with all its content."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-verify-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.withdraw(*withdraw)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        if proved:
            sandbox.write_proof(sweep.IDLE_WORKTREE_OUTPUT_RULE.record)
        # The kind cargo-berth-output is ready too, but it takes no Verify output.
        sandbox.write_proof(sweep.CARGO_BERTH_OUTPUT_RULE.record)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        # This finished output shows that the sweep removes the rows of the approved kinds.
        sandbox.host_path(sandbox.home / "worktrees/proof/unit").mkdir(parents=True)
        gone = output(build, "gone")
        made = sandbox.python("-c", VERIFY_ALLOCATE, str(LINUX_CHECKOUT), *self.CHECKOUTS.values())
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        places = dict(zip(self.CHECKOUTS, map(Path, made.stdout.splitlines()), strict=True))
        self.assertEqual({path.parent for path in places.values()},
                         {Path("/build/proof/.verify"), Path("/build/verify/.verify")})
        places["near"] = Path("/build/proof/.verify") / f"w-{'0' * 63}"
        folders = {name: sandbox.host_path(path) for name, path in places.items()}
        for name, path in folders.items():
            # Each folder has old parts of kind 1, kind 2 and kind 3.
            _ = cargo_profile(path / "debug")
            _ = unit_profile(path / "release")
            if name == "berth":
                (path / removal_guard.TEST_REPOSITORIES / "suite-0123/template/4567/.git").mkdir(parents=True)
            stamp = path / build_folders.COPY_USE_STAMP
            stamp.touch()
            if name != "recent":
                for used in (stamp, path):
                    os.utime(used, (OLD, OLD))
            if name == "unmarked":
                # The time of a folder without its use mark proves no age.
                stamp.unlink()
                os.utime(path, (OLD, OLD))
        target = sandbox.home / "linked"
        _ = shutil.copytree(folders["free"], sandbox.host_path(target))
        link = folders["free"].with_name(f"w-{'f' * 64}")
        link.symlink_to(target)
        before = inventory(build)
        linked = inventory(sandbox.host_path(target))
        with ExitStack() as builds:
            # Builds in another process namespace hold these locks.
            for lock, operation in ((folders["lease"].with_name(folders["lease"].name + ".lock"), fcntl.LOCK_SH),
                                    (folders["cargo"] / "debug/.cargo-lock", fcntl.LOCK_EX)):
                fcntl.flock(builds.enter_context(lock.open()), operation)
            result = sandbox.python("-c", VERIFY_PROOF, str(LINUX_CHECKOUT), HOLD, str(places["process"] / "debug"))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual(gone.exists(), mode != "remove", printed)
        for name in self.FREE:
            self.assertIn(f"would remove {places[name]}: ", printed)
        self.assertIn(f"kept {str(places['process'])!r}: pid ", printed)
        self.assertIn(f"kept {str(places['owner'])!r}: ", printed)
        self.assertIn(f"kept {places['berth']}: {removal_guard.GIT_METADATA}\n", printed)
        self.assertNotIn("sweep parts of ", printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        self.assertEqual(inventory(sandbox.host_path(target)), linked, printed)
        after = inventory(build)
        free = {folders[name].relative_to(build) for name in self.FREE}
        stays = {path: entry for path, entry in before.items()
                 if ".verify" in path.parts and not any(path.parts[:2] == item.parts[:2]
                                                        and path.parts[2:3] and path.parts[2].startswith(item.name)
                                                        for item in free)}
        self.assertIn(link.relative_to(build), stays)
        self.assertEqual({path: after.get(path) for path in stays}, stays, printed)
        [listing] = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
        rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]
        kind = removal_approval.RemovalKind.IDLE_WORKTREE_OUTPUT
        self.assertEqual({row.path for row in rows if sweep.row_kind(row) is kind},
                         {places[name] for name in self.FREE}, printed)
        self.assertNotIn(places["berth"], {row.path for row in rows}, printed)
        return sandbox, {name: folders[name] for name in self.FREE}, printed

    def assert_free_outputs_stay(self, folders: dict[str, Path]) -> None:
        for path in folders.values():
            for part in ("debug/deps", "debug/.fingerprint", "debug/incremental/proof-0abc/s-a-1-svh",
                         "release/incremental/proof-0aaa/out", "release/build/proof/0123456789abcdef/out"):
                self.assertEqual((path / part / "output").read_text(), CANARY)

    def test_report_mode_lists_the_unused_outputs_for_the_first_run(self) -> None:
        sandbox, folders, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        self.assert_free_outputs_stay(folders)
        listed = sandbox.script("scripts/lint/sweep.py", "first-run", "idle-worktree-output")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertEqual(listed.stdout.count(f" GiB\t{finished_output.IDLE_WORKTREE_OUTPUT_REASON}\n"), len(folders),
                         listed.stdout)
        self.assertIn(f"total: {len(folders)} rows, ", listed.stdout)
        self.assertRegex(listed.stdout, r"(?m)^first_run_sha256: [0-9a-f]{64}$")

    def test_remove_mode_removes_the_unused_outputs_with_their_side_files(self) -> None:
        _, folders, printed = self.run_sweep("remove")
        for path in folders.values():
            self.assertEqual(list(path.parent.glob(f"{path.name}*")), [], printed)
            self.assertTrue(path.parent.is_dir())

    def test_without_the_approval_each_output_stays(self) -> None:
        """The build-output and old-unit approvals and proofs remove no Verify output and no part of one."""
        _, folders, printed = self.run_sweep("remove", withdraw=(removal_approval.RemovalKind.IDLE_WORKTREE_OUTPUT,))
        self.assert_free_outputs_stay(folders)
        waits = "idle-worktree-output (unused build output of open worktrees) waits for nate's approval"
        self.assertEqual(printed.count(waits), len(folders), printed)

    def test_without_the_proof_record_each_output_stays(self) -> None:
        _, folders, printed = self.run_sweep("remove", proved=False)
        self.assert_free_outputs_stay(folders)
        waits = "unused output of an open worktree waits for the idle-worktree-output proof record"
        self.assertEqual(printed.count(waits), len(folders), printed)


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FixedFolderPartProofTests(unittest.TestCase):
    """L2828 part 6: a per-repository build folder stays whole; the sweep lists and removes only its parts."""

    def run_sweep(self, mode: str, *, build_holds: bool = False,
                  local_claim: bool = False) -> tuple[RemovalSandbox, dict[str, Path], str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-fixed-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        config = sandbox.host_path(sandbox.home / "config/build_folders.conf")
        set_removal_mode(config, mode)
        outside = sandbox.outside.read_bytes()
        fixed = sandbox.host_path(Path("/build/proof/mac"))
        parts = cargo_profile(fixed / "target" / "debug")
        _ = (fixed / "Cargo.toml").write_text(CANARY)
        for path in (fixed / "target", fixed / "target" / "debug", fixed):
            os.utime(path, (OLD, OLD))
        if local_claim:
            _ = write_fixed_folder_claim(sandbox)
        with ExitStack() as held:
            if build_holds:
                # A build of the repository holds the folder's own lease.
                lease = held.enter_context((fixed.parent / "mac.lock").open("w"))
                fcntl.flock(lease, fcntl.LOCK_EX)
            program = LOCAL_CLAIM_PROOF if local_claim else LEFTOVER_PROOF
            result = sandbox.python("-c", program, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        target = PRIVATE.parent / "mac/target"
        listed = {target / "debug/deps", target / "debug/.fingerprint",
                  target / "debug/incremental/proof-0abc/s-a-1-svh"}
        self.assertEqual(printed.count("sweep parts of "), 1, printed)
        self.assertIn(f"sweep parts of {PRIVATE.parent / 'mac'}: {len(listed)} listed (", printed)
        self.assertNotIn(f"{target} (sweep, finished", printed)
        lists = list(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        rows = [removal_guard.ListedEntry.parse(line) for path in lists for line in path.read_text().splitlines()]
        self.assertEqual({row.path for row in rows}, listed)
        self.assertEqual({row.anchor for row in rows}, {PRIVATE.parent / "mac"})
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        self.assertEqual((fixed / "Cargo.toml").read_text(), CANARY)
        for key in ("examples", "newest", "working", "unit"):
            self.assertEqual((parts[key] / "output").read_text(), CANARY, key)
        return sandbox, parts, printed

    def test_report_mode_lists_only_the_parts_of_the_fixed_folder(self) -> None:
        _, parts, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertEqual((parts[key] / "output").read_text(), CANARY, key)

    def test_remove_mode_removes_only_the_parts_and_keeps_the_fixed_folder(self) -> None:
        _, parts, printed = self.run_sweep("remove")
        for key in ("deps", "fingerprint", "older"):
            self.assertFalse(parts[key].exists(), f"{key}: {printed}")
        self.assertTrue(parts["newest"].is_dir())

    def test_remove_mode_keeps_the_parts_while_a_build_holds_the_fixed_folder(self) -> None:
        _, parts, printed = self.run_sweep("remove", build_holds=True)
        self.assertIn(f"sweep parts of {PRIVATE.parent / 'mac'}: 3 listed (", printed)
        self.assertIn(", 0 removed (", printed)
        self.assertIn("; kept 3: the folder or a child holds a lease", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertEqual((parts[key] / "output").read_text(), CANARY, f"{key}: {printed}")

    def test_mac_remove_mode_keeps_the_parts_with_a_local_repository_claim(self) -> None:
        _, parts, printed = self.run_sweep("remove", local_claim=True)
        self.assertIn("; kept 3: a Mac claim protects this folder", printed)
        for key in ("deps", "fingerprint", "older"):
            self.assertEqual((parts[key] / "output").read_text(), CANARY)


CONDITION_TWO_PROOF = """
import errno
from functools import partial
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import finished_output
from scripts.lint import sweep, tmp_sweep

proc = Path("/tmp/fake-proc")
current = os.geteuid()
for pid, cwd in ((17, "/"), (18, "/build/proof/unit/busy")):
    process = proc / str(pid)
    (process / "fd").mkdir(parents=True)
    (process / "cwd").symlink_to(cwd)
    (process / "status").write_text(f"State:\\tS\\nUid:\\t{current}\\t{current}\\t{current}\\t{current}\\n"
                                   "CapPrm:\\t0000000000000000\\nThreads:\\t1\\n")
    (process / "maps").touch()
(proc / "17/fd/3").symlink_to("/build/proof/unit/free/debug/output.d")
scandir = os.scandir


def read(path):
    if path == str(proc / "17/fd"):
        raise PermissionError(errno.EACCES, "the fixture denies access to the fd folder")
    return scandir(path)


with (patch.object(tmp_sweep, "PROC_DIR", str(proc)), patch.object(os, "scandir", side_effect=read),
      patch.object(sweep, "process_uses", partial(finished_output.process_uses, proc=str(proc)))):
    scan = tmp_sweep.removal_process_paths("/build/")
    assert isinstance(scan, tmp_sweep.ProcessUsesKnown), scan
    assert scan.unreadable_process_pids == (17,), scan
    raise SystemExit(sweep.main(["--unused-folders"]))
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class UnreadableProcessProofTests(unittest.TestCase):
    """L2828 condition 2: an unreadable process keeps no folder; a readable process keeps the folder it uses."""

    def test_remove_mode_removes_the_free_folder_and_keeps_the_used_folder(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-unreadable-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit").mkdir(parents=True)
        free, busy = output(build, "free"), output(build, "busy")
        result = sandbox.python("-c", CONDITION_TWO_PROOF, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertNotIn("kept, not listed: /build ", printed)
        self.assertIn(f"removed {str(PRIVATE / 'free')!r}", printed)
        self.assertIn(f"kept {str(PRIVATE / 'busy')!r}: pid 18 ", printed)
        self.assertFalse(free.exists())
        self.assertEqual((busy / "debug" / "output.d").read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


WORKTREE_PROOF = """
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

checkout, tools, proved = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import check_kept_without_approval

os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(source, "remote", "set-url", "origin", str(home / "proof.git"))
(source / "escape").symlink_to(home / "keep.txt")
git(source, "add", "escape")
git(source, "commit", "-q", "-m", "Link outside the worktree")
git(source, "push", "-q", "origin", "main")
units = home / "worktrees/proof/unit"
for name in ("landed", "changed", "fresh"):
    git(source, "worktree", "add", "-q", *(("-b", name) if name == "landed" else ("--detach",)), str(units / name),
        "origin/main")
git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
git(units / "landed", "push", "-q", "origin", "HEAD:main")
(units / "changed/new.txt").write_text("keep")
# A merge gate checkout and a checkout whose lock a gate holds are landed and clean, but in use.
for name in ("gate", "held"):
    git(source, "worktree", "add", "-q", "--detach", str(units / name), git(home / "proof.git", "rev-parse", "main"))
    git(units / name, "commit", "-q", "--allow-empty", "-m", f"Land the {name} work")
    git(units / name, "push", "-q", "origin", "HEAD:main")
(Path(git(units / "gate", "rev-parse", "--absolute-git-dir")) / "checkpoint-gate-owner").write_text("merge\\n")
# A merge integration checkout is landed and clean after a promotion, but its production registers it.
git(source, "worktree", "add", "-q", "-b", "proof-integration", str(units / "integration"),
    git(home / "proof.git", "rev-parse", "main"))
git(units / "integration", "commit", "-q", "--allow-empty", "-m", "Merge a phase")
git(units / "integration", "push", "-q", "origin", "HEAD:main")
git(source, "fetch", "-q", "origin")
document = source / "proof-production.md"
document.write_text(f"# Proof production\\n\\n- **Merge checkout:** `{units / 'integration'}`\\n")
record = json.loads((home / "staff.json").read_text())
for row in record["rows"]:
    if row["kind"] == "showrunner":
        row["doc"] = {"machine": "natedev", "path": str(document), "state": "live"}
        row["showrunner_log"] = "proof-log.md"
(home / "staff.json").write_text(json.dumps(record))


def sweep():
    return subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                           "--unused-folders"], capture_output=True, text=True)


with open(units / "held.lock", "w") as held:
    fcntl.flock(held, fcntl.LOCK_EX)
    if proved == "proved":
        check_kept_without_approval(RemovalKind.FINISHED_WORKTREE, sweep, units)
    result = sweep()
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


def record_sandbox_worktree(sandbox: RemovalSandbox, name: str) -> None:
    """Write the record of one worktree of the proof unit in the sandbox."""
    path = sandbox.home / "worktrees/proof/unit" / name
    _ = write_worktree_record(sandbox.host_path(sandbox.home / ".local/state/worktrees"), path,
                              sandbox.home / "rust/proof", PRIVATE / name)


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedWorktreeProofTests(unittest.TestCase):
    def test_remove_mode_keeps_the_finished_worktree_without_proof(self) -> None:
        self.check_removal(proved=False)

    def test_remove_mode_removes_only_the_finished_worktree_and_keeps_gate_checkouts(self) -> None:
        self.check_removal(proved=True)

    def check_removal(self, *, proved: bool) -> None:
        """Run the sweep. With the proof record, one run without the approval comes first and removes nothing."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktree-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        if proved:
            write_worktree_proof(sandbox.host_path(sandbox.home / "sweep" / sweep.FINISHED_WORKTREE_RULE.record))
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        write_unconfigured_berth(sandbox.host_path(sandbox.home))
        record_sandbox_worktree(sandbox, "landed")
        result = sandbox.python("-c", WORKTREE_PROOF, str(LINUX_CHECKOUT), f"{sandbox.home}:{Path(git).parent}",
                                "proved" if proved else "unproved")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        units = sandbox.home / "worktrees/proof/unit"
        local = sandbox.host_path(units)
        if proved:
            self.assertIn(f"removed worktree {str(units / 'landed')!r}", printed)
            self.assertFalse((local / "landed").exists())
        else:
            self.assertIn("wait for the finished-worktree proof record", printed)
            self.assertTrue((local / "landed/.git").exists())
            self.assertNotIn("removed worktree ", printed)
        self.assertTrue((local / "fresh" / ".git").exists())
        for name in ("gate", "held", "integration"):
            self.assertTrue((local / name / ".git").exists(), printed)
            self.assertNotIn(f"removed worktree {str(units / name)!r}", printed)
        self.assertIn(f"kept {units / 'integration'}: {checkout_safety.WorktreeKeepReason.PRODUCTION_CHECKOUT.value}", printed)
        self.assertEqual((local / "changed" / "new.txt").read_text(), "keep")
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


# Each worktree has a build folder and a branch on origin, and its commit is on main.
WORKTREE_PARTS_PROOF = """
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

checkout, tools, mode, *names = sys.argv[1:]
os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()
units = home / "worktrees/proof/unit"
source = home / "rust/proof"


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


template = home / ".claude/templates/settings_local.json"
if mode != "again":
    git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
    git(source, "remote", "set-url", "origin", str(home / "proof.git"))
    git(source, "commit", "-q", "--allow-empty", "-m", "Start")
    git(source, "push", "-q", "origin", "main")
    (Path(git(source, "rev-parse", "--absolute-git-dir")) / "info/exclude").write_text(
        "handoff.md\\n.claude/settings.local.json\\n")
    git(home / ".claude", "init", "-q", "--initial-branch=main")
    git(home / ".claude", "remote", "add", "origin", "https://example.invalid/claude_commands.git")
    template.parent.mkdir()
    for text in ("older", "current"):
        template.write_text(text)
        git(home / ".claude", "add", str(template))
        git(home / ".claude", "commit", "-q", "-m", f"Write the {text} template")
    for name in names:
        git(source, "worktree", "add", "-q", "-b", name, str(units / name), git(home / "proof.git", "rev-parse", "main"))
        git(units / name, "commit", "-q", "--allow-empty", "-m", f"Land the {name} work")
        git(units / name, "push", "-q", "origin", "HEAD:main", name)
    git(source, "fetch", "-q", "origin")
    for name, text in {"older": "older", "current": "current", "settings": "{}", "extra": "current"}.items():
        if name in names:
            (units / name / ".claude").mkdir()
            (units / name / ".claude/settings.local.json").write_text(text)
if mode in ("equal", "commits"):
    # Main gets the work of each branch in another commit. Each branch also has a clean merge of main.
    git(source, "merge", "-q", "--ff-only", "origin/main")
    git(source, "commit", "-q", "--allow-empty", "-m", "Other work")
    git(source, "push", "-q", "origin", "main")
    for name in names:
        if name == "landed":
            continue
        (units / name / name).write_text(name)
        git(units / name, "add", name)
        git(units / name, "commit", "-q", "-m", f"Add {name}")
        git(units / name, "merge", "-q", "--no-edit", "origin/main")
        git(source, "cherry-pick", f"{name}^1")
        if name == "unproved":
            (units / name / "more").write_text("keep")
            git(units / name, "add", "more")
            git(units / name, "commit", "-q", "-m", "Work not on main")
        git(units / name, "push", "-q", "origin", name)
    git(source, "push", "-q", "origin", "main")
if mode == "keeps":
    (units / "dirty/new.txt").write_text("keep")
    (units / "ignored/handoff.md").write_text("keep")
    (units / "extra/handoff.md").write_text("keep")
    # Git status shows no empty folder.
    (units / "lint-tree/package/verify-lint-copy").mkdir(parents=True)
    Path("/build/proof/unit/lint-output/target/package/verify-lint-copy").mkdir(parents=True)
    (units / "file-link/.claude").mkdir()
    (units / "file-link/.claude/settings.local.json").symlink_to(template)
    (home / "folder").mkdir()
    (home / "folder/settings.local.json").write_text("current")
    (units / "folder-link/.claude").symlink_to(home / "folder", target_is_directory=True)
    git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Work not on main")
    git(units / "moved", "commit", "-q", "--allow-empty", "-m", "Work of another machine")
    git(units / "moved", "push", "-q", "origin", "moved")
    git(units / "moved", "reset", "-q", "--hard", "HEAD~1")
    (units / "link").rename(home / "linked")
    (units / "link").symlink_to(home / "linked", target_is_directory=True)
    run = home / "run"
    (run / "phases/edit").mkdir(parents=True)
    (run / "phases/edit/worktree").write_text(str(units / "phase"))
    (run / "progress_history_state.json").write_text('{"open_phases":[{"id":"edit"}]}')
    record = json.loads((home / "staff.json").read_text())
    for row in record["rows"]:
        if row["kind"] == "showrunner":
            row["run"] = str(run)
    (home / "staff.json").write_text(json.dumps(record))
sweep = [str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"), "--unused-folders"]
merged = mode.startswith("merged=")
if merged or mode == "again":
    # The end line tells how many outputs the sweep judged.
    sweep = [sweep[0], "-c", (
        "import sys\\n"
        "sys.path.insert(0, sys.argv[1])\\n"
        "from scripts.lib import finished_output\\n"
        "from scripts.lint import sweep\\n"
        "judged = set()\\n"
        "judge, parts = finished_output.finished_build_folders, sweep.sweep_leftover_parts\\n"
        "def count_judge(*arguments, on_assess, **options):\\n"
        "    return judge(*arguments, on_assess=lambda path: (judged.add(path), on_assess(path)), **options)\\n"
        "def count_parts(outputs, *arguments, **options):\\n"
        "    judged.update(outputs)\\n"
        "    return parts(outputs, *arguments, **options)\\n"
        "finished_output.finished_build_folders, sweep.sweep_leftover_parts = count_judge, count_parts\\n"
        "status = sweep.main(['--unused-folders', *sys.argv[2:]])\\n"
        "print('judged outputs:', len(judged))\\n"
        "raise SystemExit(status)\\n"), checkout]
if merged:
    if "dirty" in names:
        (units / "dirty/new.txt").write_text("keep")
    sweep += ["--repo", str(source), *(f"--branch={branch}" for branch in mode.removeprefix("merged=").split(","))]
if mode == "stop":
    # The process stops directly after Git removed the checkout.
    sweep = [sweep[0], "-c", (
        "import os, sys\\n"
        "sys.path.insert(0, sys.argv[1])\\n"
        "from scripts.lint import sweep\\n"
        "from scripts.worktree import finished_worktrees\\n"
        "finished_worktrees.remove_output = lambda output, approval: os._exit(9)\\n"
        "sweep.main(['--unused-folders'])\\n"), checkout]
if mode == "commits":
    # A commit is made after all checks of finish, directly before the removal checks the worktree again.
    sweep = [sweep[0], "-c", (
        "import subprocess, sys\\n"
        "sys.path.insert(0, sys.argv[1])\\n"
        "from scripts.lint import sweep\\n"
        "from scripts.worktree import finished_worktrees\\n"
        "remove = finished_worktrees.remove_checkout\\n"
        "def commit_first(path, *arguments, **options):\\n"
        "    (path / 'late').write_text('keep')\\n"
        "    for command in (('add', 'late'), ('commit', '-q', '-m', 'Late work')):\\n"
        "        subprocess.run(['git', '-C', str(path), *command], check=True)\\n"
        "    return remove(path, *arguments, **options)\\n"
        "finished_worktrees.remove_checkout = commit_first\\n"
        "sys.exit(sweep.main(['--unused-folders']))\\n"), checkout]
if mode == "copies":
    # A lint run makes its copy after the sweep listed the worktree.
    sweep = [sweep[0], "-c", (
        "import sys\\n"
        "from pathlib import Path\\n"
        "sys.path.insert(0, sys.argv[1])\\n"
        "from scripts.lint import sweep\\n"
        "remove = sweep.remove_finished_worktree\\n"
        "def copy_then_remove(row, *arguments, **options):\\n"
        "    (Path('/build/proof/unit') / row.path.name / 'package/verify-lint-copy').mkdir(parents=True)\\n"
        "    return remove(row, *arguments, **options)\\n"
        "sweep.remove_finished_worktree = copy_then_remove\\n"
        "sys.exit(sweep.main(['--unused-folders']))\\n"), checkout]
if mode == "changes":
    # The settings file changes after all checks of finish, in the release of the reservations.
    sweep = [sweep[0], "-c", (
        "import sys\\n"
        "from pathlib import Path\\n"
        "sys.path.insert(0, sys.argv[1])\\n"
        "from scripts.direct import phase_reservation\\n"
        "from scripts.lint import sweep\\n"
        "def release(path, *arguments, **options):\\n"
        "    (Path(path) / '.claude/settings.local.json').write_text('changed')\\n"
        "    return []\\n"
        "phase_reservation.release_before_removal = release\\n"
        "sys.exit(sweep.main(['--unused-folders']))\\n"), checkout]
if mode == "keeps":
    worker = subprocess.Popen(["sleep", "80"], cwd=units / "process")
    with open(units / "locked.lock", "w") as locked, open("/build/proof/unit/lease.lock", "w") as lease:
        fcntl.flock(locked, fcntl.LOCK_EX)
        fcntl.flock(lease, fcntl.LOCK_SH)
        result = subprocess.run(sweep, capture_output=True, text=True)
    worker.kill()
    worker.wait()
else:
    result = subprocess.run(sweep, capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""

# Each worktree that stays, and the text that the sweep gives.
KEPT_PARTS = {
    "phase": checkout_safety.WorktreeKeepReason.OPEN_WORK.value,
    "dirty": checkout_safety.WorktreeKeepReason.DIRTY.value,
    "ignored": checkout_safety.WorktreeKeepReason.IGNORED_FILES.value,
    "settings": checkout_safety.WorktreeKeepReason.IGNORED_FILES.value,
    "extra": checkout_safety.WorktreeKeepReason.IGNORED_FILES.value,
    "file-link": checkout_safety.WorktreeKeepReason.IGNORED_FILES.value,
    "folder-link": checkout_safety.WorktreeKeepReason.DIRTY.value,
    "ahead": checkout_safety.WorktreeKeepReason.AWAITING_MAIN.value,
    "moved": "moved: ",
    "locked": checkout_safety.WorktreeKeepReason.LOCK_HELD.value,
    "process": checkout_safety.WorktreeKeepReason.IN_USE.value,
    "lease": "the build output /build/proof/unit/lease is in use: ",
    "lint-tree": finished_output.LINT_COPY_REASON,
    "lint-output": finished_output.LINT_COPY_REASON,
    "link": "",
}


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedWorktreePartsProofTests(unittest.TestCase):
    def sandbox(self, *names: str) -> RemovalSandbox:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktree-parts-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        for rule in sweep.FINISHED_WORKTREE_RULES.values():
            write_worktree_proof(sandbox.host_path(sandbox.home / "sweep" / rule.record))
        write_unconfigured_berth(sandbox.host_path(sandbox.home))
        for name in names:
            record_sandbox_worktree(sandbox, name)
            _ = output(sandbox.host_path(Path("/build")), name)
        return sandbox

    def run_sweep(self, sandbox: RemovalSandbox, mode: str, *names: str, status: int = 0) -> str:
        git = shutil.which("git")
        assert git is not None
        outside = sandbox.outside.read_bytes()
        result = sandbox.python("-c", WORKTREE_PARTS_PROOF, str(LINUX_CHECKOUT), f"{sandbox.home}:{Path(git).parent}",
                                mode, *names)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        return printed

    def parts(self, sandbox: RemovalSandbox, name: str) -> tuple[bool, bool, bool, bool]:
        """Tell which parts exist and are complete: checkout, build folder, local branch, branch on origin."""
        def branch(repo: Path) -> bool:
            return not subprocess.run(["git", "-C", str(sandbox.host_path(repo)), "show-ref", "--verify", "-q",
                                       f"refs/heads/{name}"], check=False, timeout=30).returncode

        built = sandbox.host_path(PRIVATE / name) / "debug/output.d"
        checkout = "linked" if name == "link" else f"worktrees/proof/unit/{name}"
        return (os.path.lexists(sandbox.host_path(sandbox.home / checkout) / ".git"),
                built.is_file() and built.read_text() == CANARY, branch(sandbox.home / "rust/proof"),
                branch(sandbox.home / "proof.git"))

    def test_all_four_parts_of_a_finished_worktree_go(self) -> None:
        sandbox = self.sandbox("landed")
        printed = self.run_sweep(sandbox, "remove", "landed")
        self.assertEqual(self.parts(sandbox, "landed"), (False, False, False, False), printed)
        self.assertFalse(sandbox.host_path(PRIVATE / "landed").exists())
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        for part in (sandbox.home / "worktrees/proof/unit/landed", PRIVATE / "landed"):
            self.assertEqual(records.count(json.dumps(str(part))), 1, records)

    def test_a_worktree_with_its_changes_on_main_in_other_commits_goes_and_one_with_more_work_stays(self) -> None:
        sandbox = self.sandbox("picked", "unproved")
        printed = self.run_sweep(sandbox, "equal", "picked", "unproved")
        units = sandbox.home / "worktrees/proof/unit"
        self.assertEqual(self.parts(sandbox, "picked"), (False, False, False, False), printed)
        self.assertIn(f"{units / 'picked'} (sweep, finished worktree, its changes are on main in other commits)\n", printed)
        self.assertEqual(self.parts(sandbox, "unproved"), (True, True, True, True), printed)
        self.assertIn(f"kept {units / 'unproved'}: {checkout_safety.WorktreeKeepReason.AWAITING_MAIN.value}\n", printed)
        self.assertEqual(sandbox.host_path(units / "unproved/more").read_text(), "keep")

    def test_a_worktree_with_equal_changes_waits_for_its_own_approval_and_proof(self) -> None:
        kind = removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL
        for missing in ("approval", "proof"):
            with self.subTest(missing=missing):
                sandbox = self.sandbox("landed", "picked")
                if missing == "approval":
                    sandbox.withdraw(kind)
                    reason = approval_fault_line(kind, sandbox.home)
                else:
                    sandbox.host_path(sandbox.home / "sweep" / sweep.FINISHED_WORKTREE_EQUAL_RULE.record).unlink()
                    reason = f"finished worktrees wait for the {kind.value} proof record"
                printed = self.run_sweep(sandbox, "equal", "landed", "picked")
                self.assertEqual(self.parts(sandbox, "landed"), (False, False, False, False), printed)
                self.assertEqual(self.parts(sandbox, "picked"), (True, True, True, True), printed)
                self.assertIn(reason, printed)
                picked = sandbox.home / "worktrees/proof/unit/picked"
                self.assertIn(f"kept for a manual removal list: {picked} (sweep, {sweep.FINISHED_WORKTREE_EQUAL_REASON})\n",
                              printed)

    def test_a_commit_made_before_the_removal_keeps_all_four_parts(self) -> None:
        sandbox = self.sandbox("picked")
        printed = self.run_sweep(sandbox, "commits", "picked")
        path = sandbox.home / "worktrees/proof/unit/picked"
        self.assertIn(f"kept {str(path)!r}: it is no longer a finished worktree\n", printed)
        self.assertEqual(self.parts(sandbox, "picked"), (True, True, True, True), printed)
        self.assertEqual(sandbox.host_path(path / "late").read_text(), "keep")

    def test_a_worktree_in_use_or_with_work_keeps_all_four_parts(self) -> None:
        sandbox = self.sandbox("landed", *KEPT_PARTS)
        printed = self.run_sweep(sandbox, "keeps", "landed", *KEPT_PARTS)
        units = sandbox.home / "worktrees/proof/unit"
        self.assertEqual(self.parts(sandbox, "landed"), (False, False, False, False), printed)
        for name, reason in KEPT_PARTS.items():
            with self.subTest(name=name):
                self.assertEqual(self.parts(sandbox, name), (True, True, True, True), printed)
                self.assertNotIn(f"removed worktree {str(units / name)!r}", printed)
                if reason:
                    self.assertRegex(printed, rf"(?m)^kept '?{re.escape(str(units / name))}'?: {re.escape(reason)}")
        self.assertEqual(sandbox.host_path(units / "dirty/new.txt").read_text(), "keep")
        self.assertEqual(sandbox.host_path(units / "ignored/handoff.md").read_text(), "keep")
        self.assertTrue((sandbox.host_path(units) / "link").is_symlink())

    def test_a_worktree_with_an_unchanged_copy_of_the_settings_template_goes(self) -> None:
        names = ("current", "older")
        sandbox = self.sandbox(*names)
        printed = self.run_sweep(sandbox, "remove", *names)
        for name in names:
            self.assertEqual(self.parts(sandbox, name), (False, False, False, False), printed)

    def test_a_settings_file_that_changes_before_the_removal_keeps_all_four_parts(self) -> None:
        sandbox = self.sandbox("current")
        printed = self.run_sweep(sandbox, "changes", "current")
        path = sandbox.home / "worktrees/proof/unit/current"
        self.assertIn(f"kept {str(path)!r}: ignored files that only the worktree holds: .claude/settings.local.json", printed)
        self.assertEqual(self.parts(sandbox, "current"), (True, True, True, True), printed)
        self.assertEqual(sandbox.host_path(path / ".claude/settings.local.json").read_text(), "changed")

    def test_a_lint_copy_that_comes_after_the_list_keeps_all_four_parts(self) -> None:
        sandbox = self.sandbox("landed")
        printed = self.run_sweep(sandbox, "copies", "landed")
        path = sandbox.home / "worktrees/proof/unit/landed"
        self.assertIn(f"kept {str(path)!r}: {finished_output.LINT_COPY_REASON}", printed)
        self.assertEqual(self.parts(sandbox, "landed"), (True, True, True, True), printed)

    def test_a_finished_worktree_without_approval_or_proof_keeps_all_four_parts(self) -> None:
        kind = removal_approval.RemovalKind.FINISHED_WORKTREE
        for missing in ("approval", "proof"):
            with self.subTest(missing=missing):
                sandbox = self.sandbox("landed")
                if missing == "approval":
                    sandbox.withdraw(kind)
                else:
                    sandbox.host_path(sandbox.home / "sweep" / sweep.FINISHED_WORKTREE_RULE.record).unlink()
                printed = self.run_sweep(sandbox, "remove", "landed")
                self.assertEqual(self.parts(sandbox, "landed"), (True, True, True, True), printed)

    def test_a_sweep_after_a_merge_ends_only_the_worktree_of_the_merged_branch(self) -> None:
        sandbox = self.sandbox("landed", "other", "dirty")
        units = sandbox.home / "worktrees/proof/unit"
        printed = self.run_sweep(sandbox, "merged=landed,dirty,absent", "landed", "other", "dirty")
        self.assertEqual(self.parts(sandbox, "landed"), (False, False, False, False), printed)
        self.assertFalse(sandbox.host_path(PRIVATE / "landed").exists())
        for name in ("other", "dirty"):
            self.assertEqual(self.parts(sandbox, name), (True, True, True, True), printed)
        self.assertIn(f"kept {units / 'dirty'}: {checkout_safety.WorktreeKeepReason.DIRTY.value}", printed)
        self.assertNotIn(str(units / "other"), printed)
        self.assertIn("no worktree has the merged branch 'absent'; the timer sweep covers all folders\n", printed)
        self.assertIn("judged outputs: 0\n", printed)

        printed = self.run_sweep(sandbox, "again")
        self.assertEqual(self.parts(sandbox, "other"), (False, False, False, False), printed)
        self.assertEqual(self.parts(sandbox, "dirty"), (True, True, True, True), printed)
        self.assertEqual(sandbox.host_path(units / "dirty/new.txt").read_text(), "keep")
        self.assertIn("judged outputs: 1\n", printed)

    def test_one_sweep_ends_the_worktrees_of_two_merged_branches(self) -> None:
        sandbox = self.sandbox("first", "second", "other")
        printed = self.run_sweep(sandbox, "merged=first,second", "first", "second", "other")
        for name in ("first", "second"):
            self.assertEqual(self.parts(sandbox, name), (False, False, False, False), printed)
        self.assertEqual(self.parts(sandbox, "other"), (True, True, True, True), printed)
        self.assertIn("judged outputs: 0\n", printed)

    def test_a_sweep_after_a_merge_of_an_unknown_branch_judges_nothing(self) -> None:
        sandbox = self.sandbox("landed")
        printed = self.run_sweep(sandbox, "merged=absent", "landed")
        self.assertEqual(self.parts(sandbox, "landed"), (True, True, True, True), printed)
        self.assertNotIn(str(sandbox.home / "worktrees/proof/unit/landed"), printed)
        self.assertIn("judged outputs: 0\n", printed)

    def test_the_next_sweep_ends_the_parts_that_a_stop_left(self) -> None:
        sandbox = self.sandbox("landed")
        printed = self.run_sweep(sandbox, "stop", "landed", status=9)
        self.assertEqual(self.parts(sandbox, "landed"), (False, True, True, True), printed)
        self.assertEqual(list(sandbox.host_path(sandbox.home / "worktrees/proof/unit").glob("landed*")), [])
        printed = self.run_sweep(sandbox, "again")
        self.assertEqual(self.parts(sandbox, "landed"), (False, False, False, False), printed)
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertEqual(records.count(json.dumps(str(sandbox.home / "worktrees/proof/unit/landed"))), 1, records)


MERGE_CHECKOUT_PROOF = """
import json
import os
from pathlib import Path
import subprocess
import sys

checkout, tools = sys.argv[1:]
os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(source, "remote", "set-url", "origin", str(home / "proof.git"))
git(source, "commit", "-q", "--allow-empty", "-m", "Start")
git(source, "push", "-q", "origin", "main")
units = home / "worktrees/proof/unit"


def landed(name, *add):
    git(source, "worktree", "add", "-q", *add, str(units / name), git(home / "proof.git", "rev-parse", "main"))
    git(units / name, "commit", "-q", "--allow-empty", "-m", f"Merge the {name} work")
    git(units / name, "push", "-q", "origin", "HEAD:main")


# The control: a landed, clean unit worktree that the sweep lists.
landed("landed", "-b", "landed")
# (a) A merge integration checkout on main that a production registers.
landed("registered", "-b", "proof-integration")
# (b) A merge integration checkout with a merge that is not on main yet.
landed("ahead", "-b", "proof-ahead")
git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Merge a phase that waits for promotion")
# (c) A checkout on a merge tip that a checkpoint group ref names.
landed("group", "--detach")
git(source, "update-ref", "refs/checkpoint-groups/g-20261214T111158-205a6385/s1", git(units / "group", "rev-parse", "HEAD"))
git(source, "fetch", "-q", "origin")
document = source / "proof-production.md"
document.write_text(f"# Proof production\\n\\n- **Merge checkout:** `{units / 'registered'}`\\n")
record = json.loads((home / "staff.json").read_text())
for row in record["rows"]:
    if row["kind"] == "showrunner":
        row["doc"] = {"machine": "natedev", "path": str(document), "state": "live"}
        row["showrunner_log"] = "proof-log.md"
(home / "staff.json").write_text(json.dumps(record))
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""

MERGE_CHECKOUT_KEEPS = (("registered", checkout_safety.WorktreeKeepReason.PRODUCTION_CHECKOUT),
                        ("ahead", checkout_safety.WorktreeKeepReason.AWAITING_MAIN),
                        ("group", checkout_safety.WorktreeKeepReason.CHECKPOINT_GROUP))


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class MergeCheckoutProofTests(unittest.TestCase):
    def sweep(self, mode: str) -> tuple[RemovalSandbox, str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-merge-checkout-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        write_worktree_proof(sandbox.host_path(sandbox.home / "sweep" / sweep.FINISHED_WORKTREE_RULE.record))
        git = shutil.which("git")
        assert git is not None
        write_unconfigured_berth(sandbox.host_path(sandbox.home))
        record_sandbox_worktree(sandbox, "landed")
        result = sandbox.python("-c", MERGE_CHECKOUT_PROOF, str(LINUX_CHECKOUT), f"{sandbox.home}:{Path(git).parent}")
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        units = sandbox.home / "worktrees/proof/unit"
        for name, reason in MERGE_CHECKOUT_KEEPS:
            self.assertIn(f"kept {units / name}: {reason.value}\n", printed)
            self.assertNotIn(f"{units / name} (sweep,", printed)
            self.assertNotIn(f"removed worktree {str(units / name)!r}", printed)
            self.assertTrue((sandbox.host_path(units) / name / ".git").exists(), printed)
        return sandbox, printed

    def test_report_mode_lists_no_merge_checkout(self) -> None:
        sandbox, printed = self.sweep("report")
        units = sandbox.home / "worktrees/proof/unit"
        self.assertIn(f"kept for a manual removal list: {units / 'landed'} (sweep, finished worktree)", printed)
        self.assertTrue((sandbox.host_path(units) / "landed" / ".git").exists())

    def test_remove_mode_removes_no_merge_checkout(self) -> None:
        sandbox, printed = self.sweep("remove")
        units = sandbox.home / "worktrees/proof/unit"
        self.assertIn(f"removed worktree {str(units / 'landed')!r}", printed)
        self.assertFalse((sandbox.host_path(units) / "landed").exists())


EXPIRED_PROOF = """
import os
from pathlib import Path
import subprocess
import sys

checkout, tools, hold = sys.argv[1:]
os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(source, "remote", "set-url", "origin", str(home / "proof.git"))
git(source, "commit", "-q", "--allow-empty", "-m", "Start")
git(source, "push", "-q", "origin", "main")
git(source, "fetch", "-q", "origin")
# Each worktree ignores its target link, as a real repository does.
(Path(git(source, "rev-parse", "--absolute-git-dir")) / "info/exclude").write_text("target\\n")
units = home / "worktrees/proof/unit"
for name in ("ahead", "busy", "free"):
    git(source, "worktree", "add", "-q", "--detach", str(units / name), "origin/main")
    (units / name / "target").symlink_to(Path("/build/proof/unit") / name, target_is_directory=True)
# The worktree has a commit that is not on origin/main.
git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Work not on main")
holders = []
for folder in ("busy", "7"):
    child = subprocess.Popen([sys.executable, "-c", hold, f"/build/proof/unit/{folder}/debug"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class ExpiredFolderProofTests(unittest.TestCase):
    """An unused output of an open worktree goes, also with work not on main. A folder in use stays."""

    def run_sweep(self, mode: str) -> tuple[dict[str, Path], str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-expired-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        for rule in (sweep.IDLE_WORKTREE_OUTPUT_RULE, sweep.IDLE_COPY_RULE):
            sandbox.write_proof(rule.record)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        folders = {name: output(build, name) for name in ("ahead", "busy", "free", "7")}
        for path in folders.values():
            stamp = path / build_folders.COPY_USE_STAMP
            stamp.touch()
            os.utime(stamp, (0, 0))
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python("-c", EXPIRED_PROOF, str(LINUX_CHECKOUT), str(Path(git).parent), HOLD)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertRegex(printed, rf"(?m)^kept '{PRIVATE / 'busy'}': pid \d+ ")
        self.assertIn(f"kept {str(PRIVATE / '7')!r}: {checkout_safety.WorktreeKeepReason.IN_USE.value} (pid ", printed)
        for name in ("busy", "7"):
            self.assertNotIn(f"would remove {PRIVATE / name}: ", printed)
            self.assertEqual((folders[name] / "debug" / "output.d").read_text(), CANARY, printed)
        for name in ("ahead", "free"):
            self.assertRegex(printed, rf"would remove {PRIVATE / name}: .*\(unused output of an open worktree\)")
            self.assertTrue((parent / "fixture/home/removal-proof/worktrees/proof/unit" / name / ".git").is_file(), printed)
        self.assertNotIn("(sweep, expired build folder)", printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        return folders, printed

    def test_report_mode_removes_nothing(self) -> None:
        folders, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        self.assertTrue(all(path.is_dir() for path in folders.values()), printed)

    def test_remove_mode_removes_only_unused_worktree_outputs(self) -> None:
        folders, printed = self.run_sweep("remove")
        for name in ("busy", "7"):
            self.assertNotIn(f"removed numbered copy {str(PRIVATE / name)!r}", printed)
            self.assertTrue(folders[name].is_dir(), printed)
        for name in ("ahead", "free"):
            self.assertFalse(folders[name].exists(), printed)



LOW_DISK_PROOF = """
import os
from pathlib import Path
import sys

checkout = sys.argv[1]
# The stub runs the started command at once, so the proof can read what the sweep did.
stub = Path("/tmp/test-runs/bin")
stub.mkdir(parents=True)
(stub / "systemd-run").write_text('#!/bin/sh\\nwhile [ "$1" != "--" ]; do shift; done\\nshift\\nexec "$@"\\n')
(stub / "systemd-run").chmod(0o755)
os.environ["PATH"] = f"{stub}:{os.environ['PATH']}"
sys.path.insert(0, checkout)
from scripts.lint import sweep

started = sweep.start_low_disk_sweep()
print(f"started={started}", flush=True)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class LowDiskTriggerProofTests(unittest.TestCase):
    """Low build disk starts the one unused-folder sweep; the sweep removes only what its list names."""

    def run_trigger(self, floor_gib: int) -> tuple[Path, Path, str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-low-disk-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        config = sandbox.host_path(sandbox.home / "config")
        set_removal_mode(config / "build_folders.conf", "remove")
        lint = config / "lint.conf"
        text, count = re.subn(r"(?m)^sweep_build_floor_gib\.natedev=.*$", f"sweep_build_floor_gib.natedev={floor_gib}",
                              lint.read_text())
        self.assertEqual(count, 1)
        _ = lint.write_text(text)
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/kept").mkdir(parents=True)
        gone, kept = output(build, "gone"), output(build, "kept")
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        (gone / "debug/deps").mkdir(exist_ok=True)
        (gone / "debug/deps/escape").symlink_to(sandbox.home / "keep.txt")
        result = sandbox.python("-c", LOW_DISK_PROOF, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        self.assertEqual((kept / "debug" / "output.d").read_text(), CANARY)
        return gone, kept, printed

    def test_low_build_disk_runs_the_sweep_and_it_removes_only_listed_output(self) -> None:
        gone, _, printed = self.run_trigger(10**9)
        self.assertIn("starting the unused-folder sweep", printed)
        self.assertIn("started=True", printed)
        self.assertIn(f"removed {str(PRIVATE / 'gone')!r}", printed)
        self.assertFalse(gone.exists())

    def test_build_disk_over_the_floor_starts_no_sweep(self) -> None:
        gone, _, printed = self.run_trigger(0)
        self.assertIn("started=False", printed)
        self.assertNotIn("removed ", printed)
        self.assertEqual((gone / "debug" / "output.d").read_text(), CANARY)


class LowDiskTriggerTests(unittest.TestCase):
    def start(self, settings: str, free: int) -> mock.Mock:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "lint.conf"
        _ = config.write_text(settings)
        with (mock.patch.object(build_folders, "build_root", return_value=root),
              mock.patch.object(sweep, "free_bytes", return_value=free),
              mock.patch("socket.gethostname", return_value="natedev"),
              mock.patch.object(output_sweep_request, "submit_low_disk_sweep") as submit,
              redirect_stdout(io.StringIO())):
            _ = sweep.start_low_disk_sweep(lint_settings=conf.read(config))
        return submit

    def test_free_space_under_the_floor_starts_the_sweep(self) -> None:
        submit = self.start("sweep_build_floor_gib.natedev=300\n", 299 * 2**30)
        submit.assert_called_once()

    def test_free_space_at_the_floor_starts_nothing(self) -> None:
        self.start("sweep_build_floor_gib.natedev=300\n", 300 * 2**30).assert_not_called()

    def test_no_build_floor_starts_nothing(self) -> None:
        self.start("sweep_free_floor_gib=300\n", 0).assert_not_called()


class UnusedFolderLockTests(unittest.TestCase):
    def settings(self, wait: int = 11, retry: int = 3) -> conf.ConfigRead:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "lint.conf"
        _ = write_config_fixture(path, f"disk_cleanup.lock_wait_seconds={wait}\ndisk_cleanup.lock_retry_seconds={retry}\n")
        return conf.read(path)

    def test_unusable_lock_times_raise_a_config_error(self) -> None:
        _, waiting = self.held_lock()
        for key, settings in (("lock_wait_seconds", self.settings(wait=-1)),
                              ("lock_retry_seconds", self.settings(retry=0))):
            with self.subTest(key=key), self.assertRaisesRegex(conf.Unusable, key):
                _ = sweep.take_unused_folder_lock(waiting, finished_output.ALL_SWEEP_FOLDERS, settings)

    def held_lock(self) -> tuple[io.TextIOWrapper, io.TextIOWrapper]:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-lock-")))
        running = self.enterContext((folder / "unused-folders.lock").open("a"))
        fcntl.flock(running, fcntl.LOCK_EX)
        return running, self.enterContext((folder / "unused-folders.lock").open("a"))

    def test_a_one_repository_sweep_does_not_wait(self) -> None:
        _, waiting = self.held_lock()
        scope = finished_output.RepositorySweep.__new__(finished_output.RepositorySweep)
        with mock.patch.object(time, "sleep") as sleep, redirect_stdout(io.StringIO()) as output:
            self.assertFalse(sweep.take_unused_folder_lock(waiting, scope, self.settings()))
        sleep.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_a_whole_disk_sweep_gives_up_after_its_wait(self) -> None:
        _, waiting = self.held_lock()
        wait, retry = 11, 3
        settings = self.settings(wait, retry)
        clock = [0.0]

        def advance(seconds: float) -> None:
            clock[0] += seconds

        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(time, "sleep", side_effect=advance) as sleep,
              redirect_stdout(io.StringIO()) as output):
            self.assertFalse(sweep.take_unused_folder_lock(waiting, finished_output.ALL_SWEEP_FOLDERS, settings))
        self.assertEqual(clock[0], wait)
        self.assertEqual(sleep.call_count, math.ceil(wait / retry))
        self.assertEqual(output.getvalue(), "lint sweep: another unused-folder sweep runs; this sweep waits for it\n")

    def test_a_free_lock_is_taken_at_once(self) -> None:
        running, waiting = self.held_lock()
        running.close()
        with mock.patch.object(time, "sleep") as sleep:
            self.assertTrue(sweep.take_unused_folder_lock(waiting, finished_output.ALL_SWEEP_FOLDERS, self.settings()))
        sleep.assert_not_called()

if __name__ == "__main__":
    _ = unittest.main()
