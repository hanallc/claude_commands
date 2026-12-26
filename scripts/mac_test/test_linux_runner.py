"""Check the Linux checkout process scan and the source copies to a Linux machine."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.buildlog import treekey
from scripts.lib import process_stat
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.mac_test import checkout_processes, claim_state, command_capture, eligibility, offload
from scripts.mac_test.offload_test_support import hold_fixture_offload_folder


MISSING_PROCESS_CWD = Path()


class CheckoutProcessTests(unittest.TestCase):
    root: Path = Path()
    mirror: Path = Path()
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="linux-process-")))
        self.mirror = self.root / "mirror/1"
        self.mirror.mkdir(parents=True)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        _ = self.enterContext(mock.patch.object(os, "getpid", return_value=900))

    def process(self, pid: int, *, state: str = "S", parent: int = 1, cwd: Path = MISSING_PROCESS_CWD) -> None:
        process = self.proc / str(pid)
        process.mkdir()
        fields = [state, str(parent), "100", *(["0"] * 16), "123"]
        _ = (process / "stat").write_text(f"{pid} (fixture process) " + " ".join(fields))
        _ = (process / "status").write_text(f"Uid:\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n")
        if cwd != MISSING_PROCESS_CWD:
            (process / "cwd").symlink_to(cwd)

    def scan(self, *, include_open_files: bool = False) -> tuple[int, str]:
        """Run the selector program that a clearance scan starts."""
        output = io.StringIO()
        program = checkout_processes.checkout_selector_program(include_open_files=include_open_files)
        with (mock.patch.object(checkout_processes, "PROC_ROOT", self.proc),
              mock.patch.object(sys, "argv", ["-c", str(self.mirror)]),
              redirect_stdout(output), redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as stopped):
            exec(program, {"__name__": "__main__"})
        self.assertIsInstance(stopped.exception.code, int)
        return cast(int, stopped.exception.code), output.getvalue()

    def test_scan_refuses_an_open_file_without_a_working_folder_in_the_checkout(self) -> None:
        self.process(200, cwd=self.root)
        descriptors = self.proc / "200/fd"
        descriptors.mkdir()
        handle = descriptors / "4"
        handle.symlink_to(self.mirror / "artifact (deleted)")
        self.assertEqual(self.scan(include_open_files=True), (checkout_processes.CHECKOUT_PROCESSES_UNRESOLVED, ""))
        handle.unlink()
        handle.symlink_to(self.mirror.with_name("10") / "artifact")
        _ = checkout_processes.check_open_checkout_files(self.mirror, self.proc, set())
        self.assertEqual(self.scan(include_open_files=True), (0, ""))

    def test_scan_reads_a_process_name_with_invalid_utf8(self) -> None:
        self.process(200, cwd=self.mirror)
        process = self.proc / "200"
        (process / "fd").mkdir()
        _ = (process / "stat").write_bytes(b"200 (name\xff) S 1 100 " + b"0 " * 16 + b"123")
        _ = (process / "status").write_bytes(b"Name:\tname\xff\nUid:\t" + str(os.getuid()).encode() + b"\n")
        self.assertEqual(self.scan(include_open_files=True), (0, "200\n"))

    def test_scan_refuses_an_incomplete_live_process_inventory(self) -> None:
        for pid, missing in ((201, "fd"), (202, "status"), (203, "stat"), (204, "cwd")):
            with self.subTest(missing=missing):
                self.process(pid, cwd=self.root)
                process = self.proc / str(pid)
                if missing != "fd":
                    (process / "fd").mkdir()
                    (process / missing).unlink()
                self.assertEqual(self.scan(include_open_files=True),
                                 (checkout_processes.CHECKOUT_PROCESSES_UNRESOLVED, ""))
                shutil.rmtree(process)
        self.assertEqual(self.scan(include_open_files=True), (0, ""))

    def deny_cwd(self, *pids: int) -> None:
        resolve = Path.resolve
        denied = {self.proc / str(pid) / "cwd" for pid in pids}

        def resolve_path(path: Path, strict: bool = False) -> Path:
            if path in denied:
                raise PermissionError("fixture denies cwd")
            return resolve(path, strict=strict)

        _ = self.enterContext(mock.patch.object(Path, "resolve", resolve_path))

    def test_scan_skips_a_process_of_another_user(self) -> None:
        self.process(102, cwd=self.mirror)
        _ = (self.proc / "102/status").write_text(f"Uid:\t{os.getuid() + 1}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n")

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, self.proc), ())

    def test_scan_ignores_an_unreadable_process_of_the_user(self) -> None:
        self.process(102, cwd=self.root)
        self.deny_cwd(102)

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, self.proc), ())

    def test_working_folder_and_parent_chain_select_the_processes_of_a_checkout(self) -> None:
        self.process(101, cwd=self.mirror)
        self.process(102, parent=101, cwd=self.root)
        self.process(103, parent=102, cwd=self.root)
        self.deny_cwd(103)
        other = self.mirror.with_name("2")
        other.mkdir()
        self.process(104, cwd=other)

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, self.proc), (101, 102, 103))
        self.assertEqual(self.scan(), (0, "101\n102\n103\n"))

    def test_checking_ssh_ancestors_do_not_count_as_checkout_processes(self) -> None:
        self.process(10, cwd=self.root)
        _ = (self.proc / "10/status").write_text("Uid:\t0\t0\t0\t0\n")
        self.process(200, parent=10, cwd=self.root)
        self.process(201, parent=200, cwd=self.mirror)
        self.process(900, parent=201, cwd=self.mirror)
        self.deny_cwd(200)

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, self.proc), ())

    def test_concurrent_ssh_session_with_a_root_parent_does_not_count(self) -> None:
        self.process(10, cwd=self.root)
        _ = (self.proc / "10/status").write_text("Uid:\t0\t0\t0\t0\n")
        self.process(200, parent=10, cwd=self.mirror)
        other = self.mirror.with_name("2")
        other.mkdir()
        self.process(201, parent=200, cwd=other)

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, self.proc), ())

    def test_failed_inspection_differs_from_an_incomplete_inventory(self) -> None:
        self.process(102, cwd=self.root)
        _ = (self.proc / "102/status").write_text("Name:\tfixture\n")

        self.assertEqual(self.scan(), (1, ""))

    def test_zombies_without_cwd_do_not_block_live_process_selection(self) -> None:
        self.process(100, state="Z")
        self.process(101, state="X")
        self.process(102, cwd=self.mirror)

        self.assertEqual(checkout_processes.checkout_processes(self.mirror, proc_root=self.proc), (102,))
        fields = process_stat.process_fields(102, proc_root=self.proc)
        self.assertEqual((fields[0], fields[2], fields[19]), ("S", "100", "123"))


class LinuxCopyTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    destination: Path = Path()
    commands: list[list[str]] = []
    stamps: list[str] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="linux-copy-")))
        self.source = self.root / "source"
        self.source.mkdir()
        self.destination = self.root / "received"
        self.destination.mkdir()
        self.commands, self.stamps = [], []
        _ = self.git("init", "-q")
        _ = self.git("config", "user.name", "Fixture")
        _ = self.git("config", "user.email", "fixture@example.invalid")
        registry = self.root / "build_targets.conf"
        _ = registry.write_text("targets=linux\nkind.linux=ssh\nplatform.linux=linux\nsettings.linux=linux.conf\n"
                                + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(self.root / "mac_test.conf", template="mac_test")
        _ = write_config_fixture(self.root / "linux.conf", "host=fake-linux\n", template="mac_test")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(self.root),
        })))

    def git(self, *words: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.source), *words], text=True, capture_output=True, check=True, timeout=5,
        )
        return result.stdout.strip()

    def write_source(self, name: str, contents: str) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(contents)
        return path

    def capture(self, arguments: Sequence[str],
                _deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.CommandOutput:
        argv = list(arguments)
        self.commands.append(argv)
        if argv[0] == "git":
            result = subprocess.run(argv, text=True, capture_output=True, check=False, timeout=5)
        elif argv[0] == "rsync":
            local = argv[:-1]
            if "-e" in local:
                index = local.index("-e")
                del local[index:index + 2]
            result = subprocess.run(
                [*local, f"{self.destination}/"], text=True, capture_output=True, check=False, timeout=5,
            )
        elif argv[0] == "ssh":
            self.stamps.append(argv[-1])
            return offload.CommandOutput(0, "rc=0\n", "")
        else:
            self.fail(f"Unexpected external command: {argv}")
        return offload.CommandOutput(result.returncode, result.stdout, result.stderr)

    def config(self) -> eligibility.OffloadConfig:
        return eligibility.read_config(self.root / "linux.conf")

    def test_a_copy_keeps_its_key_when_one_git_read_is_too_slow(self) -> None:
        request = offload.OffloadRequest(self.source, "hana", "copy", offload.NO_RESULT_FILE, (), owner="verify", target="linux", holder_session="fixture-session")
        identity = eligibility.KnownRepository("source", "https://example.invalid/team/hana")
        slow = treekey.KeyUnread("git status --porcelain did not end in 10 s")
        same = offload.CopiedTree(offload.KnownTreeKey("same"))
        for reads, expected in (([slow, "same", "same"], same),
                                (["same", slow, "same"], same),
                                ([slow, "same", "changed"], offload.CopiedTree(offload.UnavailableTreeKey(
                                    "the key changed during the copy from same to changed"))),
                                ([slow, slow, "same"], offload.CopiedTree(offload.UnavailableTreeKey(
                                    f"before the copy: first read: {slow.reason}; second read: {slow.reason}")))):
            with (self.subTest(reads=reads), mock.patch.object(offload, "copy_tree", return_value=True),
                  mock.patch.object(treekey, "read_tree_key", side_effect=reads) as read):
                self.assertEqual(offload.copy_tree_with_key(offload.ProcessController(), self.config(), request, identity), expected)
                self.assertEqual(read.call_count, len(reads))

    def test_second_copy_removes_deleted_files_sends_new_files_and_excludes_ignored_files(self) -> None:
        _ = self.write_source(".gitignore", "private/\n.env\n")
        dropped = self.write_source("tests/b.rs", "old test\n")
        _ = self.write_source("src/lib.rs", "original source\n")
        _ = self.write_source("private/key", "private fixture\n")
        _ = self.write_source(".env", "private environment\n")
        _ = self.write_source("target/local-build", "local build\n")
        _ = self.git("add", ".gitignore", "tests/b.rs", "src/lib.rs")
        _ = self.git("commit", "-qm", "Fixture source")
        controller = offload.ProcessController()
        controller.claim_identity = claim_state.ClaimIdentity("claim-a", "episode-a", "attempt-a")
        hold_fixture_offload_folder(self, self.destination)
        request = offload.OffloadRequest(self.source, "hana", "copy", offload.NO_RESULT_FILE, (), owner="verify", target="linux", holder_session="fixture-session")
        identity = eligibility.KnownRepository("source", "https://example.invalid/team/hana")
        with mock.patch.object(controller, "capture", side_effect=self.capture):
            self.assertTrue(offload.copy_tree(controller, self.config(), request, identity))
            self.assertEqual((self.destination / "tests/b.rs").read_text(), "old test\n")
            (self.destination / "target").mkdir()
            _ = (self.destination / "target/warm").write_text("retained build\n")
            dropped.unlink()
            _ = self.write_source("tests/new test.rs", "untracked test\n")
            _ = self.write_source("src/lib.rs", "changed source\n")

            self.assertTrue(offload.copy_tree(controller, self.config(), request, identity))

        received = {str(path.relative_to(self.destination)) for path in self.destination.rglob("*") if path.is_file()}
        self.assertEqual(received, {".gitignore", "src/lib.rs", "tests/new test.rs", "target/warm"})
        self.assertEqual((self.destination / "tests/new test.rs").read_text(), "untracked test\n")
        self.assertEqual((self.destination / "src/lib.rs").read_text(), "changed source\n")
        self.assertEqual((self.destination / "target/warm").read_text(), "retained build\n")

    def test_script_stamp_never_labels_dirty_worktree_bytes_as_the_head_commit(self) -> None:
        runner = self.write_source("scripts/mac_test/linux_runner.py", "committed runner\n")
        _ = self.write_source("config/mac_test.conf", "host=fake-linux\n")
        _ = self.write_source("config/build_folders.conf", "prefixes.verify-hold=verify-hold-\n")
        _ = self.git("add", "scripts", "config")
        _ = self.git("commit", "-qm", "Fixture scripts")
        commit = self.git("rev-parse", "HEAD")
        values = self.root / "linux.conf"
        _ = values.write_text(values.read_text() + f"parity.scripts_commit={commit}\n"
                              + "parity.rustc=rustc fixture\nparity.nextest=nextest fixture\nparity.mend=mend fixture\n")
        controller = offload.ProcessController()
        with mock.patch.object(offload, "__file__", str(self.source / "scripts/mac_test/offload.py")), \
                mock.patch.object(controller, "capture", side_effect=self.capture):
            self.assertTrue(offload.copy_tracked_scripts(controller, self.config()))
            self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
            self.assertEqual((self.destination / "config/build_folders.conf").read_text(),
                             "prefixes.verify-hold=verify-hold-\n")
            self.assertTrue(self.stamps)
            self.assertIn(commit, self.stamps[-1])
            shutil.rmtree(self.destination)
            self.destination.mkdir()
            self.stamps.clear()
            _ = runner.write_text("dirty runner\n")

            copied = offload.copy_tracked_scripts(controller, self.config())

        if copied:
            self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
            self.assertTrue(self.stamps)
            self.assertIn(commit, self.stamps[-1])
        else:
            self.assertFalse(self.stamps)
            self.assertFalse((self.destination / "scripts/mac_test/linux_runner.py").exists())

    def test_script_changes_during_transfer_never_publish_a_commit_stamp(self) -> None:
        runner = self.write_source("scripts/mac_test/linux_runner.py", "committed runner\n")
        _ = self.write_source("config/mac_test.conf", "host=fake-linux\n")
        _ = self.git("add", "scripts", "config")
        _ = self.git("commit", "-qm", "Fixture scripts")
        commit = self.git("rev-parse", "HEAD")
        values = self.root / "linux.conf"
        _ = values.write_text(values.read_text() + f"parity.scripts_commit={commit}\n"
                              + "parity.rustc=rustc fixture\nparity.nextest=nextest fixture\nparity.mend=mend fixture\n")
        controller = offload.ProcessController()
        for change in ("worktree", "commit"):
            with self.subTest(change=change):
                _ = runner.write_text("committed runner\n")
                self.stamps.clear()

                def capture(arguments: Sequence[str],
                            deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.CommandOutput:
                    result = self.capture(arguments, deadline)
                    if arguments[0] == "rsync":
                        if change == "worktree":
                            _ = runner.write_text("changed during transfer\n")
                        else:
                            _ = self.git("commit", "--allow-empty", "-qm", "Commit during transfer")
                    return result

                with mock.patch.object(offload, "__file__", str(self.source / "scripts/mac_test/offload.py")), \
                        mock.patch.object(controller, "capture", side_effect=capture):
                    copied = offload.copy_tracked_scripts(controller, self.config())

                self.assertFalse(copied)
                self.assertFalse(self.stamps)
                self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
