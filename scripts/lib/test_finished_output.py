"""Check process use before removal of finished build output."""
from __future__ import annotations

import errno
import os
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import build_folders, conf, copy_record, finished_output, removal_guard
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lint import tmp_sweep
from scripts.lint.memory_test_support import write_config_fixture
from scripts.worktree import finished_worktrees


@unittest.skipUnless(sys.platform == "linux", "requires Linux process data")
class FinishedOutputTests(unittest.TestCase):
    folder: Path = Path()
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configuration = private_copy_config(root)
        home = root / "home"
        home.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **configuration.environment, "HOME": str(home), "BUILDLOG_DIR": str(root / "buildlog"),
            "WORKTREES_STATE_DIR": str(root / "worktree-state"),
        })))
        build = build_folders.build_root()
        host = conf.host_key_name(configuration.machine)
        _ = write_config_fixture(configuration.settings,
                                 f"removal.path_templates.{host}={build}/<repo>/<unit>/<short>\n")
        self.folder = build / "proof/unit/gone"
        self.folder.mkdir(parents=True)
        _ = (self.folder / "output").write_text("finished output\n")
        (copy_record.worktree_root() / "proof/unit").mkdir(parents=True)
        guard = removal_guard.read(build_top=build, names=removal_guard.KnownNames(
            frozenset({"proof"}), frozenset({"unit"})), mount_reader=lambda: (Path("/"), build))
        self.proc = root / "proc"
        self.proc.mkdir()
        _ = self.enterContext(mock.patch.object(removal_guard, "read", return_value=guard))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "PROC_DIR", str(self.proc)))
        _ = self.enterContext(mock.patch.object(finished_output, "form_folder_use", partial(
            finished_output.form_folder_use, check_hold=lambda _: False,
            read_linux_uses=partial(finished_output.process_uses, proc=str(self.proc)),
        )))

    def process(self, pid: int, *, uid: int, cwd: Path) -> Path:
        process = self.proc / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "cwd").symlink_to(cwd)
        _ = (process / "maps").write_text("")
        _ = (process / "status").write_text(f"State:\tS\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nThreads:\t1\n")
        return process / "cwd"

    def remove_with_unreadable_cwd(self, cwd: Path) -> str:
        readlink = os.readlink

        def read[Name: (bytes, str)](path: Name, *, dir_fd: int | None = None) -> Name:
            if os.fsencode(path) == os.fsencode(cwd):
                raise PermissionError(errno.EACCES, "permission denied")
            return readlink(path, dir_fd=dir_fd)

        with mock.patch.object(os, "readlink", read):
            return finished_worktrees.remove_output(self.folder)

    def test_an_unreadable_process_of_another_user_does_not_keep_the_folder(self) -> None:
        cwd = self.process(1, uid=os.geteuid() + 1, cwd=Path("/"))
        self.assertEqual(self.remove_with_unreadable_cwd(cwd), "")
        self.assertFalse(self.folder.exists())

    def test_a_process_of_the_current_user_keeps_the_folder(self) -> None:
        _ = self.process(17, uid=os.geteuid(), cwd=self.folder)
        self.assertEqual(finished_worktrees.remove_output(self.folder), f"pid 17 {tmp_sweep.WORKS_IN} {self.folder}")
        self.assertTrue(self.folder.is_dir())

    def test_an_unreadable_process_of_the_current_user_keeps_the_folder(self) -> None:
        cwd = self.process(17, uid=os.geteuid(), cwd=Path("/"))
        reason = self.remove_with_unreadable_cwd(cwd)
        self.assertIn("process use scan is incomplete: pid 17", reason)
        self.assertIn("permission denied", reason)
        self.assertTrue(self.folder.is_dir())

    def test_removal_checks_for_a_process_that_starts_after_assessment(self) -> None:
        publish = removal_guard.RemovalList.publish

        def publish_with_holder(plan: removal_guard.RemovalList) -> Path:
            path = publish(plan)
            _ = self.process(17, uid=os.geteuid(), cwd=self.folder)
            return path

        with mock.patch.object(removal_guard.RemovalList, "publish", publish_with_holder):
            reason = finished_worktrees.remove_output(self.folder)
        self.assertEqual(reason, f"pid 17 {tmp_sweep.WORKS_IN} {self.folder}")
        self.assertTrue(self.folder.is_dir())
