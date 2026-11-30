"""Test the removal command with private paths."""

from __future__ import annotations

import contextlib
import fcntl
import io
import math
import os
import secrets
import tempfile
import time
import unittest
from datetime import datetime
from functools import cached_property
from pathlib import Path
from unittest import mock

import remove_listed as removal

APPROVAL = "Test reviewer, 2026-11-27T14:00:00-05:00"


class RemoveListedTests(unittest.TestCase):
    @cached_property
    def paths(self) -> removal.RemovalPaths:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = removal.RemovalPaths(directory / "root", directory / "proc", directory / "audit/log")
        paths.root.mkdir()
        (paths.proc / "self").mkdir(parents=True)
        (paths.proc / "self/mountinfo").touch()
        (paths.proc / "locks").touch()
        return paths

    @property
    def list_file(self) -> Path:
        return self.paths.root.parent / "list"

    def folder(self, name: str = "t-abcdefgh", *, lock: bool = True) -> Path:
        path = self.paths.root / name
        path.mkdir()
        _ = (path / "data").write_text("test data")
        if lock:
            path.with_name(path.name + ".lock").touch()
        return path

    def process(self, cwd: Path, pid: str = "123") -> Path:
        process = self.paths.proc / pid
        (process / "fd").mkdir(parents=True)
        (process / "cwd").symlink_to(cwd)
        for name in ("environ", "cmdline", "maps"):
            (process / name).touch()
        uid = os.getuid()
        _ = (process / "status").write_text(f"State:\tS (sleeping)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        return process

    def run_list(self, *entries: Path, go: bool = True) -> tuple[int, str]:
        _ = self.list_file.write_text("".join(f"{path}\n" for path in entries))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = removal.run(self.paths, self.list_file, APPROVAL if go else "")
        return status, output.getvalue()

    def test_refuses_link(self) -> None:
        actual = self.folder()
        link = actual.with_name("g-abcdefgh")
        link.symlink_to(actual)
        status, output = self.run_list(link)
        self.assertEqual(status, 1)
        self.assertIn("same real path", output)
        self.assertTrue(link.is_symlink())
        self.assertTrue(actual.is_dir())

    def test_refuses_nested_path(self) -> None:
        outer = self.folder()
        nested = outer / "g-abcdefgh"
        nested.mkdir()
        status, output = self.run_list(nested)
        self.assertEqual(status, 1)
        self.assertIn("directly under the root", output)
        self.assertTrue(nested.is_dir())

    def test_prints_and_keeps_unknown_forms_including_chrome(self) -> None:
        unknown = self.folder("unlisted", lock=False)
        chrome = self.paths.root / "com.google.Chrome.chrome_chrome_url_fetcher_example"
        _ = chrome.write_text("chrome data")
        status, output = self.run_list(unknown, chrome)
        self.assertEqual(status, 0)
        self.assertIn("kept\tunknown", output)
        self.assertIn("unknown form", output)
        self.assertIn(str(unknown), output)
        self.assertIn(str(chrome), output)
        self.assertTrue(unknown.is_dir())
        self.assertTrue(chrome.is_file())

    def test_keeps_held_lock_by_device_and_inode(self) -> None:
        entry = self.folder()
        lock = entry.with_name(entry.name + ".lock").stat()
        major, minor = os.major(lock.st_dev), os.minor(lock.st_dev)
        locks = self.paths.proc / "locks"
        _ = locks.write_text(f"1: FLOCK ADVISORY WRITE 123 {major:x}:{minor:x}:{lock.st_ino} 0 EOF\n")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the lock is held", output)
        self.assertTrue(entry.is_dir())
        _ = locks.write_text(f"1: FLOCK ADVISORY WRITE 123 {major + 1:x}:{minor:x}:{lock.st_ino} 0 EOF\n")
        status, _ = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertFalse(entry.exists())

    def test_keeps_a_busy_lock_without_relying_on_proc_locks(self) -> None:
        entry = self.folder()
        lock = entry.with_name(entry.name + ".lock")
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the lock is held", output)
        self.assertTrue(entry.is_dir())
        self.assertTrue(lock.is_file())
        self.assertFalse(self.paths.audit.exists())

    def test_keeps_an_entry_owned_by_another_user(self) -> None:
        entry = self.folder()
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the current user does not own the entry", output)
        self.assertTrue(entry.is_dir())

    def test_keeps_entry_used_as_process_cwd(self) -> None:
        entry = self.folder("fc-folder with spaces")
        _ = self.process(entry)
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue(entry.is_dir())

    def test_keeps_entry_with_mapped_file(self) -> None:
        entry = self.folder("fc-folder with spaces")
        process = self.process(self.list_file.parent)
        _ = (process / "maps").write_text(f"ab-cd r--p 00000000 00:01 4 {entry}/file with spaces (deleted)\n")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue(entry.is_dir())

    def test_restores_entry_when_an_open_descriptor_appears_after_rename(self) -> None:
        entry = self.folder()
        next_entry = self.folder("g-abcdefgh")
        process = self.process(self.list_file.parent)
        rename = removal.rename_without_replacement

        def add_descriptor(parent: int, old: str, new: str) -> None:
            rename(parent, old, new)
            if old == entry.name:
                (process / "fd/7").symlink_to(self.paths.root / new / "data")

        with mock.patch.object(removal, "rename_without_replacement", side_effect=add_descriptor):
            status, output = self.run_list(entry, next_entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue((entry / "data").is_file())
        self.assertFalse(next_entry.exists())
        self.assertFalse(list(self.paths.root.glob(".removing-*")))
        results = self.paths.audit.read_text().splitlines()
        self.assertTrue(results[1].endswith(f"\t{entry}\tkept: process 123 uses the entry"))
        self.assertTrue(results[3].endswith(f"\t{next_entry}\tremoved"))

    def test_process_scan_ignores_only_its_own_review_descriptor(self) -> None:
        entry = self.folder()
        here = self.process(self.list_file.parent, str(os.getpid()))
        (here / "fd/7").symlink_to(entry)
        removal.check_processes(self.paths.proc, os.getuid(), entry, review_directory=7)
        (here / "fd/8").symlink_to(entry / "data")
        with self.assertRaisesRegex(removal.KeepEntry, "uses the entry"):
            removal.check_processes(self.paths.proc, os.getuid(), entry, review_directory=7)
        (here / "fd/8").unlink()
        other = self.process(self.list_file.parent)
        (other / "fd/7").symlink_to(entry / "data")
        with self.assertRaisesRegex(removal.KeepEntry, "process 123 uses the entry"):
            removal.check_processes(self.paths.proc, os.getuid(), entry, review_directory=7)

    def check_temporary_variable(self, key: str) -> None:
        entry = self.folder()
        subfolder = entry / "nested"
        subfolder.mkdir()
        process = self.process(self.list_file.parent)
        (self.list_file.parent / "alias").symlink_to(subfolder)
        _ = (process / "environ").write_bytes(os.fsencode(f"{key}=alias/..") + b"\0")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue(entry.is_dir())

    def test_resolves_tmpdir_symlinks_before_parent_components(self) -> None:
        self.check_temporary_variable("TMPDIR")

    def test_resolves_tmp_symlinks_before_parent_components(self) -> None:
        self.check_temporary_variable("TMP")

    def test_resolves_temp_symlinks_before_parent_components(self) -> None:
        self.check_temporary_variable("TEMP")

    def test_keeps_entry_with_full_path_in_command_line(self) -> None:
        entry = self.folder("fc-folder with spaces")
        process = self.process(self.list_file.parent)
        _ = (process / "cmdline").write_bytes(b"test\0--cache=" + os.fsencode(entry) + b"\0")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue(entry.is_dir())

    def test_keeps_entry_when_current_user_process_path_is_unreadable(self) -> None:
        entry = self.folder()
        process = self.process(self.list_file.parent)
        (process / "maps").unlink()
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 has an unreadable path", output)
        self.assertTrue(entry.is_dir())

    def test_checks_readable_paths_of_another_users_process(self) -> None:
        entry = self.folder()
        process = self.process(self.list_file.parent)
        (process / "cwd").unlink()
        uid = os.getuid() + 1
        _ = (process / "status").write_text(f"State:\tS (sleeping)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        _ = (process / "cmdline").write_bytes(b"program\0" + os.fsencode(entry) + b"\0")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("process 123 uses the entry", output)
        self.assertTrue(entry.is_dir())

    def test_keeps_recent_file_without_lock(self) -> None:
        entry = self.folder(lock=False)
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("changed in the last 60 minutes", output)
        self.assertTrue((entry / "data").is_file())

    def test_keeps_entry_with_unreadable_file(self) -> None:
        entry = self.folder()
        original_access = os.access

        def can_read(name: str, mode: int, *, dir_fd: int) -> bool:
            return name != "data" and original_access(name, mode, dir_fd=dir_fd)

        with mock.patch.object(os, "access", side_effect=can_read):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("unreadable file", output)
        self.assertTrue((entry / "data").is_file())

    def test_keeps_entry_with_a_nested_mount(self) -> None:
        entry = self.folder("fc-folder with spaces")
        mount = os.fsencode(entry / "mount").replace(b" ", rb"\040")
        _ = (self.paths.proc / "self/mountinfo").write_bytes(b"10 1 00:11 / " + mount + b" rw - tmpfs tmpfs rw\n")
        status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the entry contains a mount", output)
        self.assertTrue(entry.is_dir())

    def test_removes_entry_then_its_side_files(self) -> None:
        entry = self.folder()
        lock = entry.with_name(entry.name + ".lock")
        lease = entry.with_name(entry.name + ".lease.json")
        lease.touch()
        neighbor = self.folder("g-abcdefgh")
        original = removal.remove_tree
        unlink = os.unlink

        def assert_lock_held() -> None:
            with lock.open("rb") as handle, self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def check_order(root_fd: int, name: str, directory: int, progress: removal.RemovalProgress) -> None:
            assert_lock_held()
            self.assertTrue(lease.is_file())
            original(root_fd, name, directory, progress)

        def check_lock_unlink(name: str, *, dir_fd: int) -> None:
            if name == lock.name:
                self.assertFalse(entry.exists())
                self.assertFalse(list(self.paths.root.glob(".removing-*")))
                self.assertFalse(lease.exists())
                assert_lock_held()
            unlink(name, dir_fd=dir_fd)

        with (mock.patch.object(removal, "remove_tree", side_effect=check_order),
              mock.patch.object(os, "unlink", side_effect=check_lock_unlink)):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("removed\tt-\tcount=1", output)
        self.assertIn("df before", output)
        self.assertIn("df after", output)
        self.assertFalse(entry.exists())
        self.assertFalse(lock.exists())
        self.assertFalse(lease.exists())
        self.assertTrue(neighbor.is_dir())

    def test_writes_audit_record_before_removing_entry(self) -> None:
        entry = self.folder()
        rename = removal.rename_without_replacement

        def inspect_record(root_fd: int, old: str, new: str) -> None:
            self.assertEqual(old, entry.name)
            self.assertTrue(entry.is_dir())
            private = entry.with_name(new)
            self.assertRegex(private.name, r"^\.removing-[0-9a-f]{32}$")
            self.assertFalse(private.exists())
            fields = self.paths.audit.read_text().rstrip("\n").split("\t")
            self.assertIsNotNone(datetime.fromisoformat(fields[0]).tzinfo)
            self.assertEqual(fields[1:3], [str(entry), f"reviewed list {self.list_file}"])
            form = entry.parent / ".removing-<32 hex digits>"
            self.assertEqual(fields[3], f"realpath same; private path {private}; form {form}")
            self.assertEqual(fields[4:6], ["lock free; process scan clean", "temporary test data: t-"])
            self.assertTrue(fields[6])
            self.assertEqual(fields[7:], [APPROVAL])
            rename(root_fd, old, new)

        with mock.patch.object(removal, "rename_without_replacement", side_effect=inspect_record):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn(f"Private name form: {entry.parent}/.removing-<32 hex digits>", output)
        self.assertFalse(entry.exists())

    def test_removes_an_inner_link_and_keeps_its_target(self) -> None:
        entry = self.folder()
        neighbor = self.folder("g-abcdefgh")
        (entry / "link").symlink_to(neighbor)
        status, _ = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertFalse(entry.exists())
        self.assertEqual((neighbor / "data").read_text(), "test data")

    def test_keeps_an_unlocked_entry_changed_after_the_audit_write(self) -> None:
        entry = self.folder(lock=False)
        data = entry / "data"
        last_change = max(entry.stat().st_ctime, data.stat().st_ctime)
        cutoff = math.nextafter(last_change, math.inf)
        audit = removal.write_audit

        def update_data(log: Path, fields: tuple[str, ...], uid: int) -> None:
            audit(log, fields, uid)
            if len(fields) == 8:
                _ = data.write_text("new data")
                self.assertGreaterEqual(data.stat().st_ctime, cutoff)

        with (mock.patch.object(time, "time", return_value=cutoff + removal.RECENT_SECONDS),
              mock.patch.object(removal, "write_audit", side_effect=update_data)):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the renamed entry changed in the last 60 minutes", output)
        self.assertEqual(data.read_text(), "new data")
        self.assertFalse(entry.with_name(entry.name + ".lock").exists())
        self.assertTrue(self.paths.audit.read_text().splitlines()[1].endswith(
            f"\t{entry}\tkept: the renamed entry changed in the last 60 minutes"))

    def test_removes_an_unlocked_entry_without_creating_a_lock(self) -> None:
        entry = self.folder(lock=False)
        with mock.patch.object(removal, "RECENT_SECONDS", -1):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("removed\tt-\tcount=1", output)
        self.assertEqual(list(self.paths.root.iterdir()), [])

    def test_rejects_a_different_inode_at_the_private_name(self) -> None:
        entry = self.folder()
        saved = entry.with_name("saved")
        replacement = entry.with_name("replacement")
        replacement.mkdir()
        _ = (replacement / "data").write_text("replacement")
        rename = removal.rename_without_replacement

        def substitute(parent: int, old: str, new: str) -> None:
            if old == entry.name:
                rename(parent, old, saved.name)
                rename(parent, replacement.name, old)
            rename(parent, old, new)

        with mock.patch.object(removal, "rename_without_replacement", side_effect=substitute):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the directory entry changed", output)
        self.assertEqual((saved / "data").read_text(), "test data")
        self.assertEqual((entry / "data").read_text(), "replacement")
        self.assertFalse(list(self.paths.root.glob(".removing-*")))

    def test_does_not_replace_an_existing_private_name(self) -> None:
        entry = self.folder()
        occupied = self.paths.root / ".removing-collision"
        occupied.mkdir()
        with mock.patch.object(secrets, "token_hex", return_value="collision"):
            status, output = self.run_list(entry)
        self.assertEqual(status, 1)
        self.assertIn("File exists", output)
        self.assertTrue(entry.is_dir())
        self.assertTrue(occupied.is_dir())

    def test_failed_restore_keeps_both_directories_and_audits_partial(self) -> None:
        entry = self.folder()
        next_entry = self.folder("g-abcdefgh")
        process = self.process(self.list_file.parent)
        rename = removal.rename_without_replacement

        def reuse_original_path(parent: int, old: str, new: str) -> None:
            rename(parent, old, new)
            if old == entry.name:
                entry.mkdir()
                _ = (entry / "data").write_text("new user's data")
                _ = (process / "cmdline").write_bytes(os.fsencode(entry) + b"\0")

        with mock.patch.object(removal, "rename_without_replacement", side_effect=reuse_original_path):
            status, output = self.run_list(entry, next_entry)
        self.assertEqual(status, 1)
        self.assertIn("process 123 uses the entry", output)
        self.assertIn("Cannot restore", output)
        self.assertIn("Run stopped", output)
        self.assertEqual((entry / "data").read_text(), "new user's data")
        private, = self.paths.root.glob(".removing-*")
        self.assertEqual((private / "data").read_text(), "test data")
        _, result = self.paths.audit.read_text().splitlines()
        self.assertIn(f"\t{entry}\tpartial: ", result)
        self.assertIn(f"Cannot restore {private} to {entry}:", result)
        self.assertTrue((next_entry / "data").is_file())

    def test_refuses_a_mount_that_appears_during_removal(self) -> None:
        entry = self.folder()
        original = removal.mount_id

        def find_mount(descriptor: int) -> int:
            mount = original(descriptor)
            name = os.readlink(f"/proc/self/fd/{descriptor}")
            return mount + 1 if name.endswith("/data") else mount

        with mock.patch.object(removal, "mount_id", side_effect=find_mount):
            status, output = self.run_list(entry)
        self.assertEqual(status, 0)
        self.assertIn("the entry contains a mount: data", output)
        self.assertFalse(list(self.paths.root.glob(".removing-*")))
        self.assertEqual((entry / "data").read_text(), "test data")
        result = self.paths.audit.read_text().splitlines()[1]
        self.assertTrue(result.endswith(f"\t{entry}\tkept: the entry contains a mount: data"))

    def test_removal_error_restores_surviving_content_and_records_partial(self) -> None:
        entry = self.folder()
        _ = (entry / "survivor").write_text("keep this")
        unlink = os.unlink

        def remove_one(name: str, *, dir_fd: int) -> None:
            if name == "survivor":
                raise OSError("fixture removal error")
            unlink(name, dir_fd=dir_fd)

        listdir = os.listdir

        def ordered_entries(directory: int) -> list[str]:
            return sorted(listdir(directory))

        with (mock.patch.object(os, "unlink", side_effect=remove_one),
              mock.patch.object(os, "listdir", side_effect=ordered_entries)):
            status, output = self.run_list(entry)
        self.assertEqual(status, 1)
        self.assertIn("fixture removal error", output)
        self.assertFalse((entry / "data").exists())
        self.assertEqual((entry / "survivor").read_text(), "keep this")
        self.assertFalse(list(self.paths.root.glob(".removing-*")))
        self.assertIn(f"\t{entry}\tpartial: ", self.paths.audit.read_text().splitlines()[1])

    def test_audit_result_records_the_original_path_and_removal(self) -> None:
        entry = self.folder()
        status, _ = self.run_list(entry)
        self.assertEqual(status, 0)
        before, after = self.paths.audit.read_text().splitlines()
        self.assertEqual(len(before.split("\t")), 8)
        timestamp, name, result = after.split("\t")
        self.assertIsNotNone(datetime.fromisoformat(timestamp).tzinfo)
        self.assertEqual(name, str(entry))
        self.assertEqual(result, "removed")

    def test_stops_when_the_audit_result_cannot_be_written(self) -> None:
        entry = self.folder()
        next_entry = self.folder("g-abcdefgh")
        write = removal.write_audit

        def fail_result(log: Path, fields: tuple[str, ...], uid: int) -> None:
            if len(fields) == 3:
                raise OSError("fixture audit error")
            write(log, fields, uid)

        with mock.patch.object(removal, "write_audit", side_effect=fail_result):
            status, output = self.run_list(entry, next_entry)
        self.assertEqual(status, 1)
        self.assertIn("removed. Cannot write the audit result: fixture audit error", output)
        self.assertIn("Run stopped", output)
        self.assertFalse(entry.exists())
        self.assertTrue(next_entry.exists())
        record, = self.paths.audit.read_text().splitlines()
        self.assertIn(f"\t{entry}\t", record)

    def test_processes_every_list_line_and_keeps_unlisted_entry(self) -> None:
        first = self.folder()
        second = self.folder("fc-second")
        third = self.folder("g-abcdefgh")
        fourth = self.folder("mg-fourth")
        unlisted = self.folder("mg-unlisted")
        status, output = self.run_list(first, second, third, fourth)
        self.assertEqual(status, 0)
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertFalse(third.exists())
        self.assertFalse(fourth.exists())
        self.assertTrue(unlisted.is_dir())
        self.assertNotIn(str(unlisted), output)
        self.assertEqual(len(self.paths.audit.read_text().splitlines()), 8)

    def test_dry_run_checks_eligible_entry_without_writing(self) -> None:
        entry = self.folder()
        status, output = self.run_list(entry, go=False)
        self.assertEqual(status, 0)
        self.assertIn("dry-run: eligible", output)
        self.assertTrue(entry.is_dir())
        self.assertFalse(self.paths.audit.exists())

    def test_command_defaults_to_dry_run(self) -> None:
        with mock.patch.object(removal, "run", return_value=0) as run:
            self.assertEqual(removal.main([str(self.list_file)]), 0)
        run.assert_called_once_with(mock.ANY, self.list_file, "")

    def test_go_uses_its_argument_for_the_approval(self) -> None:
        with mock.patch.object(removal, "run", return_value=0) as run:
            self.assertEqual(removal.main([str(self.list_file), "--go", APPROVAL]), 0)
        run.assert_called_once_with(mock.ANY, self.list_file, APPROVAL)

    def test_command_requires_approval_for_go(self) -> None:
        with (mock.patch.object(removal, "run") as run, contextlib.redirect_stderr(io.StringIO()) as diagnostic,
              self.assertRaises(SystemExit) as exit_status):
            _ = removal.main([str(self.list_file), "--go"])
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("--go", diagnostic.getvalue())
        run.assert_not_called()

    def test_command_rejects_invalid_approval_and_removed_options(self) -> None:
        rejected = (
            ["--go", ""], ["--go", "Reviewer"], ["--go", "Reviewer, "], ["--go", "Reviewer, date\n"],
            ["--limit", "3"], ["--yes", APPROVAL], ["--dry-run"],
        )
        for arguments in rejected:
            with (self.subTest(arguments=arguments), mock.patch.object(removal, "run") as run,
                  contextlib.redirect_stderr(io.StringIO())):
                with self.assertRaises(SystemExit) as exit_status:
                    _ = removal.main([str(self.list_file), *arguments])
                self.assertEqual(exit_status.exception.code, 2)
                run.assert_not_called()
