"""Test worktree creation and removal through the public commands."""
from __future__ import annotations
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
import errno
import fcntl
import json
import os
import re
from pathlib import Path
from select import select
from types import SimpleNamespace
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from contextvars import Context
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from scripts.lib import checkout_safety
from scripts.lib import build_folders_test_support, conf_fixture
from scripts.buildlog.store import host_name
from scripts.agents import restart, shutdown_record
from scripts.lib import build_folders, conf, git_files, scratch
from scripts.lint import tmp_sweep
from scripts.lint.memory_test_support import require_prefix_before_legacy, write_config_fixture
from scripts.production import staff
from scripts.production.production_names import CARGO_LINER_PRODUCTION
from scripts.production.test_production_doc import enrolled_document
from scripts.worktree import worktree_links, worktree_records, worktrees
from scripts.worktree.worktree_lifecycle_test_support import CHECKOUT, WORKTREES, WorktreeLifecycleFixture


BIND_MOVES = """
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import git_files
from scripts.lint import tmp_sweep
from scripts.worktree import worktree_records, worktrees

repo, mounted, workspace, build, proc = map(Path, sys.argv[1:])
tmp_sweep.PROC_DIR = str(proc)
check = TestCase()
for name in ("fresh", "resume"):
    old = mounted / name
    new = workspace / "origin/fixture-unit" / name
    worktree_records.git(repo, "worktree", "add", "-b", name, str(old))
    entry = git_files.at(old).git_dir
    target = old / "target"
    target.mkdir()
    (target / "artifact").write_text("warm")
    target_inode = target.stat().st_ino
    check.assertEqual(old.stat().st_dev, workspace.stat().st_dev)
    if name == "resume":
        with (patch.object(worktrees, "_worktree_copy_required", return_value=False),
              check.assertRaisesRegex(worktree_records.Refused, "Invalid cross-device link")):
            worktrees.move_worktree(old, "origin", "fixture-unit", name)
        planned = worktrees.read_move(worktrees.move_file(old))
        check.assertEqual(planned.stage, worktrees.MoveStage.PLANNED)
        check.assertEqual(planned.copy_tag, "")

    notices = StringIO()
    with redirect_stderr(notices):
        check.assertEqual(worktrees.move_worktree(old, worktrees.MoveRepository.FROM_ORIGIN, "fixture-unit", name), new)
    journal = worktrees.read_move(worktrees.move_file(old))
    check.assertTrue(journal.copy_tag)
    check.assertEqual(journal.stage, worktrees.MoveStage.FINISHED)
    # Nate: "i don't want links at the old path".
    check.assertFalse(os.path.lexists(old))
    check.assertEqual(git_files.at(new).git_dir, entry)
    check.assertEqual(worktree_records.git(new, "branch", "--show-current").stdout.strip(), name)
    check.assertEqual((new / "code.txt").read_text(), "base\\n")
    output = build / "origin/fixture-unit" / name
    check.assertEqual((new / "target").readlink(), output)
    check.assertEqual(list(output.iterdir()), [])
    backup_target = journal.backup / "target"
    check.assertEqual(backup_target.stat().st_ino, target_inode)
    check.assertEqual((backup_target / "artifact").read_text(), "warm")
    check.assertIn(f"kept for a manual removal list: {journal.backup} (worktrees,", notices.getvalue())
    check.assertIn(f"kept for a manual removal list: {backup_target} (worktrees, the checkout's earlier Cargo target)",
                   notices.getvalue())
"""


BIND_WORKTREE_USE = """
import subprocess
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from scripts.lint import tmp_sweep
from scripts.worktree import worktree_records, worktrees

old, proc, cwd, expected = map(Path, sys.argv[1:5])
child_code, *child_args = sys.argv[5:]
tmp_sweep.PROC_DIR = str(proc)
check = TestCase()
with subprocess.Popen([sys.executable, "-c", child_code, *child_args], cwd=cwd,
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
    link = child.stdout.readline().strip()
    check.assertTrue(link)
    process = Path("/proc") / str(child.pid)
    (proc / str(child.pid)).symlink_to(process, target_is_directory=True)
    check.assertEqual((process / link).readlink(), expected)
    with (patch.object(worktrees, "_worktree_copy_required", return_value=True),
          check.assertRaisesRegex(worktree_records.Refused, f"pids {child.pid}")):
        worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
check.assertTrue(old.is_dir() and not old.is_symlink())
"""


class SessionTempMoveTests(unittest.TestCase):
    root: Path = Path()
    old: Path = Path()
    new: Path = Path()
    projects: Path = Path()
    first_session: Path = Path()
    second_session: Path = Path()
    legacy: Path = Path()
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old = self.root / "checkout-old"
        self.new = self.root / "checkout-new"
        account = self.root / "home/.claude2"
        self.projects = account / "projects"
        session_root = self.root / "session"
        temp_name = f"claude-{os.getuid()}"
        self.first_session = session_root / "first" / temp_name
        self.second_session = session_root / "second" / temp_name
        self.legacy = self.root / "tmp" / temp_name
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.enterContext(patch.dict(os.environ, SESSION_TEMP_ROOT=str(session_root), HERDR_PROC=str(self.proc)))
        _ = self.enterContext(patch.object(sys, "platform", "linux"))
        _ = self.enterContext(patch.object(worktree_links, "_LEGACY_TEMP_PARENT", self.legacy.parent))
        _ = self.enterContext(patch.object(worktree_links, "config_dirs", return_value=[account]))
        _ = self.enterContext(patch.object(worktree_links, "live_session_starts",
                                          return_value=worktree_links.SessionStarts((), ())))

    def source(self, root: Path) -> Path:
        return root / worktree_links.project_folder(self.old)

    def destination(self, root: Path) -> Path:
        return root / worktree_links.project_folder(self.new)

    def write_temp_files(self, root: Path) -> Path:
        project = self.source(root)
        for relative in ("fixture-id/scratchpad/note.md", "fixture-id/tasks/task.output"):
            path = project / relative
            path.parent.mkdir(parents=True)
            _ = path.write_text(relative)
        return project

    def test_temp_project_names_stay_held_through_move_record_and_rollback(self) -> None:
        source = self.write_temp_files(self.first_session)
        target = self.destination(self.first_session)
        names = build_folders.path_change_names((source, target))
        self.assertEqual(len(names), 2)
        move = worktree_links.transcript_moves(self.old, self.new)
        rename = build_folders.rename_checked
        checked: list[Path] = []

        def check_holds() -> None:
            for name in names:
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((name,), borrow=False)):
                    self.fail(f"{name.path} was free")

        def checked_rename(old: Path, new: Path, expected: tuple[int, int]) -> None:
            check_holds()
            rename(old, new, expected)
            checked.append(old)

        with (patch.object(build_folders, "rename_checked", checked_rename),
              self.assertRaisesRegex(ValueError, "fixture record failure"), move.renaming()):
            check_holds()
            self.assertTrue(target.is_dir())
            raise ValueError("fixture record failure")
        self.assertEqual(checked, [source, target])
        self.assertTrue(source.is_dir())
        self.assertFalse(target.exists())

    def test_live_session_refuses_temp_folder_move(self) -> None:
        old = self.write_temp_files(self.first_session)
        starts = worktree_links.SessionStarts((worktree_links.SessionStart("fixture-id", 102, (self.old,)),), ())

        with (patch.object(worktree_links, "live_session_starts", return_value=starts),
              patch.object(build_folders, "rename_checked") as rename,
              self.assertRaisesRegex(ValueError, re.escape(str(old)) + ": live session fixture-id")):
            worktree_links.transcript_moves(self.old, self.new).apply()

        rename.assert_not_called()
        self.assertTrue(old.is_dir())
        self.assertFalse(os.path.lexists(self.destination(self.first_session)))

    def test_process_cwd_or_open_file_refuses_temp_folder_move(self) -> None:
        old = self.write_temp_files(self.second_session)
        _ = self.write_temp_files(self.first_session)
        pid = 102
        process = self.proc / str(pid)
        (process / "fd").mkdir(parents=True)
        other_uid = os.geteuid() + 1
        _ = (process / "status").write_text(f"State:\tS\nUid:\t{other_uid}\t{other_uid}\nThreads:\t1\n")
        (process / "root").symlink_to(self.root)
        cwd = old / "fixture-id/scratchpad"
        opened = old / "fixture-id/tasks/task.output"
        (process / "cwd").symlink_to(cwd)
        with patch.object(build_folders, "rename_checked") as rename:
            with self.assertRaisesRegex(ValueError, re.escape(str(cwd)) + f": pid {pid} works in it"):
                worktree_links.transcript_moves(self.old, self.new).apply()
            (process / "cwd").unlink()
            (process / "cwd").symlink_to(self.root)
            (process / "fd/3").symlink_to(opened)
            with self.assertRaisesRegex(ValueError, re.escape(str(opened)) + f": pid {pid} holds a file open"):
                worktree_links.transcript_moves(self.old, self.new).apply()
            (process / "fd/3").unlink()
            for folder in (self.proc / "self", process):
                (folder / "ns").mkdir(parents=True)
                (folder / "ns/mnt").symlink_to(f"mnt:[{folder.name}]")
            _ = (self.proc / "self/mountinfo").write_text("1 0 8:1 / / rw - ext4 disk rw\n")
            _ = (process / "mountinfo").write_text(f"2 1 8:1 {cwd} /box rw - ext4 disk rw\n")
            reason = re.escape(str(cwd)) + f": pid {pid} has it mounted in a sealed program"
            with self.assertRaisesRegex(ValueError, reason):
                worktree_links.transcript_moves(self.old, self.new).apply()
        rename.assert_not_called()

        for field, path in (("cwd", cwd), ("3", opened)):
            with self.subTest(lsof_field=field):
                result = subprocess.CompletedProcess(["lsof"], 0, f"p{pid}\nf{field}\nn{path}\n", "")
                with (patch.object(sys, "platform", "darwin"),
                      patch.object(subprocess, "run", return_value=result) as command,
                      patch.object(build_folders, "rename_checked") as rename,
                      self.assertRaisesRegex(ValueError, re.escape(str(path)) + f": pid {pid} ")):
                    worktree_links.transcript_moves(self.old, self.new).apply()
                command.assert_called_once()
                rename.assert_not_called()
        for root in (self.first_session, self.second_session):
            self.assertTrue(self.source(root).is_dir())
            self.assertFalse(os.path.lexists(self.destination(root)))

    def test_real_temp_destination_refuses_move_and_prior_link_is_replaced(self) -> None:
        first = self.write_temp_files(self.first_session)
        second = self.write_temp_files(self.second_session)
        first_destination = self.destination(self.first_session)
        second_destination = self.destination(self.second_session)
        first_destination.symlink_to(first.name, target_is_directory=True)
        move = worktree_links.transcript_moves(self.old, self.new)
        second_destination.mkdir()

        for apply in (move.apply, lambda: worktree_links.transcript_moves(self.old, self.new).apply()):
            with (patch.object(build_folders, "rename_checked") as rename,
                  self.assertRaisesRegex(ValueError, re.escape(str(second_destination)) + ": existing session temp")):
                apply()
            rename.assert_not_called()
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())
            self.assertEqual(first_destination.readlink(), Path(first.name))
            self.assertEqual(list(second_destination.iterdir()), [])

        second_destination.rmdir()
        worktree_links.transcript_moves(self.old, self.new).apply()
        for root in (self.first_session, self.second_session):
            self.assertFalse(os.path.lexists(self.source(root)))
            destination = self.destination(root)
            self.assertFalse(destination.is_symlink())
            for relative in ("fixture-id/scratchpad/note.md", "fixture-id/tasks/task.output"):
                self.assertEqual((destination / relative).read_text(), relative)

    def test_prior_link_at_temp_source_stays(self) -> None:
        project = self.write_temp_files(self.legacy)
        earlier = project.with_name("earlier-project")
        _ = project.rename(earlier)
        project.symlink_to(earlier.name, target_is_directory=True)

        with patch.object(build_folders, "rename_checked") as rename:
            worktree_links.transcript_moves(self.old, self.new).apply()

        rename.assert_not_called()
        self.assertEqual(project.readlink(), Path(earlier.name))
        self.assertTrue((earlier / "fixture-id/tasks/task.output").is_file())
        self.assertFalse(os.path.lexists(self.destination(self.legacy)))

    def test_failed_temp_rename_restores_all_folders_and_links_in_reverse_order(self) -> None:
        roots = (self.projects, self.first_session, self.second_session, self.legacy)
        transcript = self.source(self.projects) / "conversation.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text("conversation")
        for root in roots[1:]:
            _ = self.write_temp_files(root)
        for root in (self.first_session, self.legacy):
            self.destination(root).symlink_to(self.source(root).name, target_is_directory=True)
        real_rename = build_folders.rename_checked
        attempts: list[Path] = []

        def fail_once(source: Path, destination: Path, expected: tuple[int, int]) -> None:
            attempts.append(source)
            if source == self.source(self.legacy):
                raise OSError(errno.EACCES, "fixture rename failure")
            real_rename(source, destination, expected)

        with (patch.object(build_folders, "rename_checked", side_effect=fail_once),
              self.assertRaisesRegex(OSError, re.escape(str(self.source(self.legacy))))):
            worktree_links.transcript_moves(self.old, self.new).apply()

        self.assertEqual(attempts, [*(self.source(root) for root in roots),
                                    *(self.destination(root) for root in reversed(roots[:-1]))])
        self.assertEqual(transcript.read_text(), "conversation")
        for root in roots[1:]:
            self.assertTrue((self.source(root) / "fixture-id/tasks/task.output").is_file())
        for root in (self.first_session, self.legacy):
            self.assertEqual(self.destination(root).readlink(), Path(self.source(root).name))
        for root in (self.projects, self.second_session):
            self.assertFalse(os.path.lexists(self.destination(root)))

    def test_a_folder_that_replaces_the_checked_project_stays_in_place(self) -> None:
        source = self.write_temp_files(self.first_session)
        destination = self.destination(self.first_session)
        saved = source.with_name("saved-project")
        destination.symlink_to(source.name, target_is_directory=True)
        rename = worktree_links.ProjectFolderRename
        ready, checked = rename.require_ready, rename.require_folder

        def replace_folder(path: Path) -> None:
            _ = path.rename(saved)
            path.mkdir()
            _ = (path / "note.md").write_text("other work")

        def replace_source(folder: worktree_links.ProjectFolderRename) -> None:
            ready(folder)
            replace_folder(source)

        def replace_destination(folder: worktree_links.ProjectFolderRename, path: Path) -> None:
            checked(folder, path)
            replace_folder(destination)

        move, = worktree_links.transcript_moves(self.old, self.new).folders
        with (patch.object(rename, "require_ready", replace_source),
              self.assertRaisesRegex(OSError, re.escape(str(source)) + ": the move source changed")):
            move.apply()
        self.assertEqual((source / "note.md").read_text(), "other work")
        self.assertEqual(destination.readlink(), Path(source.name))

        (source / "note.md").unlink()
        source.rmdir()
        _ = saved.rename(source)
        move.apply()
        with (patch.object(rename, "require_folder", replace_destination),
              self.assertRaisesRegex(OSError, re.escape(str(destination)) + ": the move source changed")):
            move.restore()
        self.assertEqual((destination / "note.md").read_text(), "other work")
        self.assertFalse(os.path.lexists(source))
        self.assertTrue((saved / "fixture-id/tasks/task.output").is_file())

    def test_a_project_folder_made_after_the_check_stays(self) -> None:
        source = self.write_temp_files(self.first_session)
        destination = self.destination(self.first_session)
        rename = worktree_links.ProjectFolderRename
        ready = rename.require_ready
        made: list[int] = []

        def make_destination(folder: worktree_links.ProjectFolderRename) -> None:
            ready(folder)
            destination.mkdir()
            made.append(destination.stat().st_ino)

        move, = worktree_links.transcript_moves(self.old, self.new).folders
        with patch.object(rename, "require_ready", make_destination), self.assertRaises(FileExistsError):
            move.apply()
        self.assertEqual([destination.stat().st_ino], made)
        self.assertTrue((source / "fixture-id/tasks/task.output").is_file())

    def test_an_error_after_the_project_rename_restores_the_folder_and_its_link(self) -> None:
        source = self.write_temp_files(self.first_session)
        destination = self.destination(self.first_session)
        destination.symlink_to(source.name, target_is_directory=True)
        rename = build_folders.rename_checked

        def change_mounts(old: Path, new: Path, expected: tuple[int, int]) -> None:
            rename(old, new, expected)
            if old == source:
                raise build_folders.RemovalTreeChanged("fixture mount change")

        with (patch.object(build_folders, "rename_checked", change_mounts),
              self.assertRaisesRegex(OSError, "fixture mount change")):
            worktree_links.transcript_moves(self.old, self.new).apply()
        self.assertTrue((source / "fixture-id/tasks/task.output").is_file())
        self.assertEqual(destination.readlink(), Path(source.name))

    def test_missing_temp_source_leaves_that_root_untouched(self) -> None:
        old = self.write_temp_files(self.legacy)
        existing = self.destination(self.first_session)
        existing.mkdir(parents=True)
        _ = (existing / "keep").write_text("current data")

        worktree_links.transcript_moves(self.old, self.new).apply()

        self.assertFalse(os.path.lexists(old))
        self.assertTrue((self.destination(self.legacy) / "fixture-id/tasks/task.output").is_file())
        self.assertEqual((existing / "keep").read_text(), "current data")
        self.assertFalse(self.second_session.parent.exists())


    def test_background_jobs_name_each_task_output_a_process_holds(self) -> None:
        tasks = self.first_session / "project" / "moved-session/tasks"
        tasks.mkdir(parents=True)
        running, finished = tasks / "brunning.output", tasks / "bfinished.output"
        for path in (running, finished):
            _ = path.write_text("")
        pid = 102
        process = self.proc / str(pid)
        (process / "fd").mkdir(parents=True)
        other_uid = os.geteuid() + 1
        _ = (process / "status").write_text(f"State:\tS\nUid:\t{other_uid}\t{other_uid}\nThreads:\t1\n")
        (process / "root").symlink_to(self.root)
        (process / "cwd").symlink_to(self.root)
        (process / "fd/1").symlink_to(running)
        _ = (process / "cmdline").write_bytes(b"/bin/zsh\0-c\0gate.py --affected\0")

        self.assertEqual(worktree_links.session_background_jobs("moved-session"),
                         (worktree_links.BackgroundJob("brunning", "/bin/zsh -c gate.py --affected"),))
        self.assertEqual(worktree_links.session_background_jobs("other-session"), ())

    def test_session_conversation_moves_to_the_project_folder_of_the_new_checkout(self) -> None:
        # List 921: hana's conversation stayed in a folder named for an earlier launch folder.
        earlier = self.projects / worktree_links.project_folder(self.root / "earlier/docs")
        other = earlier / "other-session.jsonl"
        transcript = earlier / "moved-session.jsonl"
        tool_results = earlier / "moved-session/tool-results/result.txt"
        tool_results.parent.mkdir(parents=True)
        for path in (other, transcript, tool_results):
            _ = path.write_text(path.name)
        destination = self.destination(self.projects)

        worktree_links.transcript_moves(self.old, self.new, session="moved-session").apply()

        self.assertEqual((destination / "moved-session.jsonl").read_text(), "moved-session.jsonl")
        self.assertEqual((destination / "moved-session/tool-results/result.txt").read_text(), "result.txt")
        self.assertEqual(sorted(path.name for path in earlier.iterdir()), ["other-session.jsonl"])

    def test_project_link_keeps_the_conversation_in_the_same_folder(self) -> None:
        earlier = self.source(self.projects)
        transcript = earlier / "moved-session.jsonl"
        note = earlier / "moved-session/note"
        note.parent.mkdir(parents=True)
        _ = transcript.write_text("conversation")
        _ = note.write_text("saved")
        destination = self.destination(self.projects)
        destination.symlink_to(earlier, target_is_directory=True)

        result = worktree_links.place_conversation("moved-session", self.new)

        self.assertEqual(result, worktree_links.ConversationPlaced(False))
        self.assertTrue(destination.is_symlink())
        self.assertEqual(transcript.read_text(), "conversation")
        self.assertEqual(note.read_text(), "saved")

    def test_compressed_session_conversation_moves(self) -> None:
        earlier = self.projects / worktree_links.project_folder(self.root / "earlier")
        compressed = earlier / "moved-session.jsonl.zst"
        compressed.parent.mkdir(parents=True)
        _ = compressed.write_bytes(b"compressed")
        destination = self.destination(self.projects)

        worktree_links.transcript_moves(self.old, self.new, session="moved-session").apply()

        self.assertEqual((destination / "moved-session.jsonl.zst").read_bytes(), b"compressed")
        self.assertEqual(list(earlier.iterdir()), [])

    def test_failed_move_returns_the_session_conversation_and_removes_the_new_folder(self) -> None:
        earlier = self.projects / worktree_links.project_folder(self.root / "earlier")
        transcript = earlier / "moved-session.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text("conversation")
        session_folder = earlier / "moved-session"
        session_folder.mkdir()
        real_rename = os.rename

        def fail_folder(source: Path, destination: Path) -> None:
            if source == session_folder:
                raise OSError(errno.EACCES, "fixture rename failure")
            real_rename(source, destination)

        with (patch.object(os, "rename", side_effect=fail_folder), self.assertRaises(OSError)):
            worktree_links.transcript_moves(self.old, self.new, session="moved-session").apply()

        self.assertEqual(transcript.read_text(), "conversation")
        self.assertTrue(session_folder.is_dir())
        self.assertFalse(os.path.lexists(self.destination(self.projects)))

    def test_session_conversation_joins_the_side_folder_claude_already_made(self) -> None:
        # List 921: after a move, Claude writes new side entries in the new folder and keeps the old file.
        earlier = self.projects / worktree_links.project_folder(self.root / "earlier")
        transcript = earlier / "moved-session.jsonl"
        old_result = earlier / "moved-session/tool-results/old.txt"
        old_result.parent.mkdir(parents=True)
        destination = self.destination(self.projects)
        new_result = destination / "moved-session/tool-results/new.txt"
        new_result.parent.mkdir(parents=True)
        for path in (transcript, old_result, new_result):
            _ = path.write_text(path.name)

        move = worktree_links.conversation_move("moved-session", self.new)
        move.apply()

        self.assertEqual((destination / "moved-session.jsonl").read_text(), "moved-session.jsonl")
        self.assertEqual(sorted(path.name for path in new_result.parent.iterdir()), ["new.txt", "old.txt"])
        self.assertEqual(list(earlier.iterdir()), [])
        move.restore()
        self.assertEqual(transcript.read_text(), "moved-session.jsonl")
        self.assertEqual(old_result.read_text(), "old.txt")
        self.assertEqual(sorted(path.name for path in new_result.parent.iterdir()), ["new.txt"])

    def test_same_named_side_file_keeps_the_conversation_in_place(self) -> None:
        earlier = self.projects / worktree_links.project_folder(self.root / "earlier")
        transcript = earlier / "moved-session.jsonl"
        old_result = earlier / "moved-session/result.txt"
        old_result.parent.mkdir(parents=True)
        new_result = self.destination(self.projects) / "moved-session/result.txt"
        new_result.parent.mkdir(parents=True)
        for path in (transcript, old_result, new_result):
            _ = path.write_text(str(path))

        with self.assertRaisesRegex(FileExistsError, "different conversation entry"):
            worktree_links.conversation_move("moved-session", self.new).apply()
        self.assertEqual(transcript.read_text(), str(transcript))
        self.assertEqual(old_result.read_text(), str(old_result))

    def test_session_conversation_already_in_its_folder_stays(self) -> None:
        destination = self.destination(self.projects)
        transcript = destination / "moved-session.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text("conversation")

        with patch.object(os, "rename") as rename:
            worktree_links.transcript_moves(self.old, self.new, session="moved-session").apply()

        rename.assert_not_called()
        self.assertEqual(transcript.read_text(), "conversation")


def use_test_production(path: Path) -> None:
    snapshot = staff.StaffSnapshot.decode(path.read_text())
    rows = tuple(replace(row, kind="test_showrunner") if row.kind == "showrunner"
                 else replace(row, kind="test_unit") if row.kind == "unit" else row for row in snapshot.rows)
    _ = path.write_text(replace(snapshot, rows=rows).encode())


class WorktreeLayoutFixture(WorktreeLifecycleFixture):
    def layout_fixture(self, mode: str = "enforce", *, source: Path | None = None) -> None:
        config = Path(self.environment["CONF_DIR"])
        build = self.root / "build"
        scratch_root = self.root / "scratch"
        session_root = self.root / "session-root"
        host_key = conf.local_host_key_name()
        main = source if source is not None else self.home / "rust/origin"
        _ = write_config_fixture(config / "build_folders.conf",
            f"roots.workspace={self.trees}\nroots.build={build}\nmain_checkout.origin={main}\n"
            + build_folders_test_support.worktree_build_root_settings(build)
            + f"roots.gate={self.root / 'gate'}\n"
            + f"roots.scratch={scratch_root}\nroots.scratch.{host_key}={scratch_root}\n"
            + f"roots.session={session_root}\nroots.session.{host_key}={session_root}\n"
            + f"folders.check={mode}\n# range: 0..1\nlocks.probe_wait_seconds=0.01\n"
            + "# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n")
        copies = config / "copies.conf"
        _ = write_config_fixture(copies, "git_timeout_seconds=5\n")

    def next_flat_fixture(self) -> None:
        self.layout_fixture()
        registry = self.root / "sessions"
        registry.mkdir()
        self.environment.update(HERDR_PROC=str(self.proc), NOTIFIER_SESSIONS_DIR=str(registry))


class WorktreeLifecycleTests(WorktreeLayoutFixture):
    def test_named_removal_confirms_the_reservation_before_the_first_notice(self) -> None:
        from scripts.berth import work_name
        from scripts.direct import phase_reservation
        from scripts.lib import berth_board

        path = self.make_layout("fixture-unit", "p1")
        (git_files.at(path).common_dir / phase_reservation.LEDGER_DIRECTORY).mkdir(exist_ok=True)
        run = self.root / "run"
        directory = phase_reservation.phase_directory(run, "1")
        _ = phase_reservation.enroll(directory, "1", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(path))
        _ = (directory / work_name.WORK_NAME_FILE).write_text("fixture-key")
        checkpoint = self.git(path, "rev-parse", "HEAD")
        _ = self.git(path, "update-ref", "refs/remotes/origin/main", checkpoint)
        self.environment["UNIT_HISTORY_DIR"] = str(run / "history")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", checkpoint)))
        phase_reservation.committed(directory, checkpoint)
        snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        owner = next(row for row in snapshot.rows if row.name == "fixture-unit")
        record = staff.StaffSnapshot((replace(owner, run=staff.OpenRun(run)),))

        def notice(_folder: Path, _reason: str) -> None:
            self.assertTrue(path.is_dir())
            self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
            self.assertEqual((directory / phase_reservation.RELEASED_FILE).read_text().strip(), checkpoint)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "staff_record", return_value=record),
              patch.object(berth_board, "read_board", return_value=berth_board.Board(())),
              patch.object(phase_reservation, "_reservation_board_data", return_value={
                  "reservation_id": "r1", "lifecycle": {"status": "released_after_checkpoint", "protected_tip": checkpoint}}),
              patch.object(phase_reservation, "session_reservation", return_value=("r1", "c1")),
              patch.object(phase_reservation, "_lifecycle", side_effect=[
                  {"status": "active"}, {"status": "released_after_checkpoint", "protected_tip": checkpoint}]),
              patch.object(phase_reservation, "_berth") as berth,
              patch.object(worktrees, "report_retained_folder", side_effect=notice) as report):
            self.assertEqual(worktrees.remove_named("fixture-unit", "p1"), [])
        berth.assert_called_once_with(path, "release", "r1", session_key="fixture-key")
        self.assertTrue(report.called)

    def test_cleanup_and_end_landed_keep_an_enrolled_integration_and_its_refs(self) -> None:
        _ = self.git(self.repository, "switch", "main")
        doc = self.repository / "docs/fixture-production-live.md"
        enrolled_document(doc, self.merge_tree)
        staff_file = Path(self.environment["STAFF_FILE"])
        fields = cast(dict[str, object], json.loads(staff_file.read_text()))
        runner = cast(list[dict[str, object]], fields["rows"])[0]
        cast(dict[str, object], runner["doc"])["path"] = str(doc)
        runner["showrunner_log"] = "docs/fixture-log.md"
        _ = staff_file.write_text(json.dumps(fields))
        _ = self.commit(self.merge_tree, "landed.txt", "landed\n")
        self.publish(self.merge_tree, "integration")
        record = self.record_path(self.merge_tree)
        record.parent.mkdir(parents=True)
        _ = record.write_text(json.dumps({
            "version": 1, "path": str(self.merge_tree), "repo": str(self.repository),
            "branch": "integration", "base": self.base, "merge_branch": "integration",
            "owner": "fixture-production", "made_at": datetime.now(UTC).isoformat(),
        }))
        refs = self.git(self.repository, "for-each-ref", "--format=%(refname) %(objectname)")
        remote = self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")
        for kind in ("showrunner", "test_showrunner"):
            with self.subTest(kind=kind):
                if kind == "test_showrunner":
                    use_test_production(staff_file)
                cleanup = self.cleanup_result(self.merge_tree)
                self.assertEqual(cleanup.returncode, 1)
                self.assertIn("protected production", cleanup.stdout)
                kept, = self.finish_landed()
                self.assertEqual(kept["kind"], "Kept")
                self.assertIn("protected production", kept["detail"])
                for discard in (False, True):
                    result = self.finish_worktree(self.merge_tree, discard=discard)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"protected production checkout {self.merge_tree}", result.stdout)
                self.assertTrue(record.is_file())
                self.assertEqual((self.merge_tree / "landed.txt").read_text(), "landed\n")
                self.assertEqual(self.git(self.repository, "for-each-ref", "--format=%(refname) %(objectname)"), refs)
                self.assertEqual(self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)"), remote)

    def test_finish_ends_a_landed_test_unit_worktree_outside_the_merge_checkout(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        doc = self.repository / "docs/fixture-production-live.md"
        enrolled_document(doc, self.merge_tree)
        _ = self.bind_showrunner_document(doc)
        use_test_production(Path(self.environment["STAFF_FILE"]))
        tree = self.trees / "landed"
        self.make(tree, "landed")
        _ = self.on_main(tree, "landed")
        result = self.finish_worktree(tree)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_ended(tree, "landed")

    def test_cargo_liner_record_update_reverses_only_the_original_main_targets(self) -> None:
        state = self.state / "made"
        state.mkdir(parents=True)
        other_repo = self.root / "other"
        _ = self.git(self.root, "init", "--initial-branch=main", str(other_repo))
        staff_file = Path(self.environment["STAFF_FILE"])
        fields = cast(dict[str, object], json.loads(staff_file.read_text()))
        runner = cast(list[dict[str, object]], fields["rows"])[0]
        runner["name"] = CARGO_LINER_PRODUCTION
        document = Path(cast(str, cast(dict[str, object], runner["doc"])["path"]))
        _ = document.write_text("# Production\n")
        _ = staff_file.write_text(json.dumps(fields))
        target_branch = f"{CARGO_LINER_PRODUCTION}-merges-integration"
        for name, repository, target in (("cargo", self.repository, "main"),
                                         ("integration", self.repository, target_branch),
                                         ("other", other_repo, "main")):
            path = self.trees / name
            _ = self.record_path(path).write_text(json.dumps({
                "version": 1, "path": str(path), "repo": str(repository),
                "branch": name, "base": self.base, "merge_branch": target,
                "owner": name, "made_at": datetime.now(UTC).isoformat(),
            }))
        receipt = self.root / "retarget.json"
        python = self.home / ".claude/scripts/lib/py"
        arguments = [str(python), str(WORKTREES), "cargo-liner-target"]
        for repository, switches, target, count in (
                (other_repo, [], "main", 0),
                (self.repository, [], target_branch, 1), (self.repository, [], target_branch, 0),
                (self.repository, ["--reverse"], "main", 1), (self.repository, ["--reverse"], "main", 0)):
            with self.subTest(repository=repository, reverse=bool(switches), count=count):
                result = self.command(self.repository, arguments + [str(repository), target_branch, str(receipt)] + switches)
                if repository == other_repo:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"{other_repo}: expected {self.repository}, the repository of {document}", result.stderr)
                    self.assertFalse(receipt.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"updated {count}", result.stdout)
                for name, expected in (("cargo", target), ("integration", target_branch), ("other", "main")):
                    record = self.record(self.trees / name)
                    self.assertEqual(record["merge_branch"], expected)

    def test_cargo_liner_retarget_keeps_a_replaced_record(self) -> None:
        path = self.trees / "cargo"
        target = f"{CARGO_LINER_PRODUCTION}-merges-integration"
        record = worktrees.new_record(path, "cargo", self.repository, self.base, "cargo", "main")
        receipt = self.root / "retarget.json"
        lock = worktrees.move_lock

        @contextmanager
        def replace_before_lock() -> Generator[None]:
            worktrees.write_record(record)
            with lock():
                yield

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "cargo_liner_main", return_value=self.repository)):
            worktrees.write_record(record)
            with patch.object(worktrees, "move_lock", side_effect=replace_before_lock):
                self.assertEqual(worktrees.retarget_cargo_liner_records(self.repository, target, receipt), 0)
            self.assertEqual(worktrees.checkout_record(path), record)

    def test_next_flat_reports_no_items(self) -> None:
        self.next_flat_fixture()
        result = self.next_flat_command()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "No old flat paths.\n", ""))
        self.assertEqual(self.next_flat_json(), {"left": 0})

    def test_next_flat_reports_one_link_then_the_other_kinds_in_order(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        checkout = self.add_linked_tree(main, self.trees / "a checkout", "old")
        spare = self.trees / "b unused"
        spare.mkdir()
        repo_link = self.trees / "origin/c link"
        repo_link.parent.mkdir()
        repo_link.symlink_to(self.root / "missing")
        (repo_link.parent / "fixture-unit/worktree").mkdir(parents=True)
        top_link = self.trees / "z link"
        top_link.symlink_to(checkout)
        for link, left in ((repo_link, 3), (top_link, 2)):
            fields = {"path": str(link), "kind": "old link", "owner": "none",
                      "fix": shlex.join(["rm", str(link)]), "left": left}
            self.assertEqual(self.next_flat_json(), fields)
            self.assertEqual(self.next_flat_json(), fields)
            link.unlink()
        self.assertEqual(self.next_flat_json(), {
            "path": str(checkout), "kind": "old flat checkout", "owner": "none",
            "fix": None, "reason": "missing unit word", "left": 1,
        })
        _ = checkout.rename(self.root / "outside")
        self.assertEqual(self.next_flat_json(), {
            "path": str(spare), "kind": "unused folder", "owner": "none",
            "fix": shlex.join(["rm", "-r", "--", str(spare)]), "left": 0,
        })

    def test_next_flat_reports_the_move_for_a_staffed_unit(self) -> None:
        self.next_flat_fixture()
        folder = self.add_linked_tree(self.repository, self.trees / "old unit", "legacy-unit")
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        unit = next(row for row in snapshot.rows if row.kind == "unit")
        updated = replace(unit, worktree=staff.PresentWorktree(host_name(), folder))
        _ = staff_file.write_text(replace(snapshot, rows=(updated, *(row for row in snapshot.rows if row != unit))).encode())
        destination = self.trees / "origin/fixture-unit/worktree"
        fix = shlex.join([str(self.home / ".claude/scripts/lib/py"),
                          str(self.home / ".claude/scripts/production/unit_move.py"),
                          "move-folder", "--unit", str(unit.id), "--to", str(destination)])
        result = self.next_flat_command()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, f"Path: {folder}\nKind: old flat checkout\nOwner: {unit.id}\n"
                                        + f"Fix: {fix}\nItems left: 0\n")
        self.assertEqual(self.next_flat_json(), {
            "path": str(folder), "kind": "old flat checkout", "owner": str(unit.id), "fix": fix, "left": 0,
        })

    def test_next_flat_reports_a_repo_link_without_a_model_checkout(self) -> None:
        self.next_flat_fixture()
        link = self.trees / "retired-repo/old-worktree"
        link.parent.mkdir()
        link.symlink_to(self.root / "missing")
        self.assertEqual(self.next_flat_json(), {
            "path": str(link), "kind": "old link", "owner": "none", "fix": shlex.join(["rm", str(link)]), "left": 0,
        })

    def test_next_flat_reports_the_move_for_a_showrunner_document(self) -> None:
        self.next_flat_fixture()
        folder = self.add_linked_tree(self.repository, self.trees / "old production", "legacy-production")
        doc = folder / "docs/production.md"
        _ = doc.write_text("# Fixture production\n")
        showrunner = self.bind_showrunner_document(doc)
        destination = self.trees / "origin/fixture-production/worktree"
        fix = shlex.join([str(self.home / ".claude/scripts/lib/py"),
                          str(self.home / ".claude/scripts/production/unit_move.py"),
                          "move-folder", "--unit", str(showrunner.id), "--to", str(destination)])
        self.assertEqual(self.next_flat_json(), {
            "path": str(folder), "kind": "old flat checkout", "owner": str(showrunner.id), "fix": fix, "left": 0,
        })

    def test_migration_and_next_flat_report_the_same_showrunner_move(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        checkout = self.add_linked_tree(main, self.home / "rust/current-production", "integration-copy")
        archived = self.add_linked_tree(main, self.trees / "wrapped production", "archive-copy")
        archive_doc = archived / "docs/wrapped-production.md"
        _ = archive_doc.write_text("# Wrapped production\n")
        doc = checkout / "docs/production.md"
        _ = doc.write_text("# Fixture production\n")
        showrunner = self.bind_showrunner_document(doc)
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        identity = staff.StaffId(str(uuid4()))
        wrapped = staff.StaffRow(identity, "showrunner", "wrapped", staff.StaffRoot(), current_session=identity,
                                 doc=staff.WrappedDoc(host_name(), archive_doc))
        _ = staff_file.write_text(replace(snapshot, rows=(*snapshot.rows, wrapped)).encode())
        python = str(self.home / ".claude/scripts/lib/py")
        destination = self.trees / "origin/fixture-production/worktree"
        move_runner = shlex.join([python, str(self.home / ".claude/scripts/production/unit_move.py"),
                                  "move-folder", "--unit", str(showrunner.id), "--to", str(destination)])
        move_archive = shlex.join([python, str(self.home / ".claude/scripts/worktree/worktrees.py"),
                                   "move", str(archived), "wrapped", "worktree"])
        command = self.migration_command("--all")
        with patch.object(worktree_links, "_darwin_agents", return_value={}):
            for flags in (["--dry-run"], []):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, 0, result.stderr)
                for folder, fix in ((checkout, move_runner), (archived, move_archive)):
                    self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(f"keep {folder}:")],
                                     [f"keep {folder}: Nate's go required; {fix}"])
                    self.assertTrue(folder.is_dir())
                    self.assertFalse(folder.is_symlink())
        self.assertFalse(destination.exists())
        self.assertEqual(self.next_flat_json(), {
            "path": str(checkout), "kind": "old flat checkout", "owner": str(showrunner.id),
            "fix": move_runner, "left": 1,
        })
        sessions = worktree_links.SessionStarts((worktree_links.SessionStart("archive", 101, (archived,)),), ())
        with patch.object(worktree_links, "live_session_starts", return_value=sessions):
            result = self.command(self.root, [*command, "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"keep {archived}: a live session uses the archived showrunner checkout", result.stdout)
        self.assertNotIn(move_archive, result.stdout)

    def test_next_flat_reads_the_unit_and_short_name_from_an_unstaffed_checkout(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        folder = self.add_linked_tree(main, self.trees / "origin-fixture-unit-review path", "review")
        fix = shlex.join([str(self.home / ".claude/scripts/lib/py"),
                          str(self.home / ".claude/scripts/worktree/worktrees.py"),
                          "move", str(folder), "fixture-unit", "review path"])
        self.assertEqual(self.next_flat_json(), {
            "path": str(folder), "kind": "old flat checkout", "owner": "none", "fix": fix, "left": 0,
        })

    def test_next_flat_excludes_a_model_checkout_and_its_parents(self) -> None:
        self.next_flat_fixture()
        folder = self.add_linked_tree(self.repository, self.trees / "origin/fixture-unit/worktree", "model")
        _ = self.add_linked_tree(self.repository, folder / "child", "nested")
        link = self.trees / "other/fixture-unit/worktree"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.root / "missing")
        self.assertEqual(self.next_flat_json(), {"left": 0})

    @unittest.skipUnless(sys.platform == "linux", "requires a fixture process folder")
    def test_next_flat_keeps_folders_with_staff_or_live_sessions(self) -> None:
        self.next_flat_fixture()
        staffed = self.trees / "a staffed"
        staffed.mkdir()
        self.migration_unit("staffed", staff.PresentWorktree(host_name(), staffed))
        live = self.trees / "b live"
        (live / "child").mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(live, target_is_directory=True)
        process = self.proc / "123"
        process.mkdir()
        _ = (process / "cmdline").write_bytes(b"claude\0")
        _ = (process / "environ").write_bytes(f"PWD={alias / 'child'}\0".encode())
        unused = self.trees / "c unused"
        (unused / "child").mkdir(parents=True)
        self.assertEqual(self.next_flat_json(), {
            "path": str(unused), "kind": "unused folder", "owner": "none",
            "fix": shlex.join(["rm", "-r", "--", str(unused)]), "left": 0,
        })

    def test_next_flat_changes_no_fixture_file(self) -> None:
        self.next_flat_fixture()
        main = self.migration_main()
        folder = self.add_linked_tree(main, self.trees / "origin-fixture-unit-review", "review")
        (self.trees / "spare").mkdir()
        self.environment["CONF_READ_LOG"] = str(self.root / "config-reads")

        def tree_state() -> dict[Path, tuple[int, int, bytes | Path]]:
            result: dict[Path, tuple[int, int, bytes | Path]] = {}
            for path in self.root.rglob("*"):
                status = path.lstat()
                contents = path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else b""
                result[path] = (status.st_mode, status.st_mtime_ns, contents)
            return result

        before = tree_state()
        result = self.next_flat_command()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn(str(folder), result.stdout)
        self.assertEqual(self.next_flat_json()["path"], str(folder))
        self.assertEqual(tree_state(), before)

    def test_move_command_reads_origin_and_resumes_with_the_warm_target(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        target = old / "target"
        target.mkdir()
        _ = (target / "artifact").write_text("warm")
        inode = target.stat().st_ino
        checkout = git_files.at(old)
        new = self.trees / "origin/fixture-unit/cli"
        output = self.root / "build/origin/fixture-unit/cli"
        output.parent.mkdir(parents=True)
        command = [sys.executable, str(WORKTREES), "move", str(old), "fixture-unit", "cli"]
        with output.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            blocked = self.command(self.root, command)
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("the build folder lock is held", blocked.stderr)
        self.assertFalse(output.exists())
        self.assertEqual((new / "target").stat().st_ino, inode)
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.RELOCATED)
        for _attempt in range(2):
            moved = self.command(self.root, command)
            self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
            self.assertEqual(moved.stdout, f"{new}\n")
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertEqual(git_files.at(new).git_dir, checkout.git_dir)
        self.assertEqual((new / "target").readlink(), output)
        self.assertEqual(output.stat().st_ino, inode)
        self.assertEqual((output / "artifact").read_text(), "warm")
        self.assertEqual(list(new.parent.glob(".saved-target-*")), [])

    def test_managed_move_journal_protects_both_ends_before_the_staff_write(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        new = old.with_name("new")
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_update_worktree_staff", side_effect=InterruptedError("before staff write")),
              self.assertRaisesRegex(InterruptedError, "before staff write")):
            _ = worktrees.move_worktree(old, "origin", "demo", "new")
        self.assertTrue(new.is_dir())
        self.assertFalse(old.exists())

        check = """
from pathlib import Path
import sys
from scripts.lib import build_folders
paths = tuple(Path(value) for value in sys.argv[1:])
for path in paths:
    print(build_folders.publication_removal_use(build_folders.publication_names((path,))))
"""
        build = self.root / "build/origin/demo"
        tested = (old, new, build / "old", build / "new")
        recovered = self.command(self.root, [sys.executable, "-c", check, *map(str, tested)])
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(len(recovered.stdout.splitlines()), len(tested))
        for line in recovered.stdout.splitlines():
            self.assertIn("worktree move", line)
        moved = self.command(self.root, [sys.executable, str(WORKTREES), "move", str(old), "demo", "new"])
        self.assertEqual(moved.returncode, 0, moved.stderr)
        cleared = self.command(self.root, [sys.executable, "-c", check, *map(str, tested)])
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(cleared.stdout.strip(), "")

    def test_managed_move_clears_the_ended_worktree_pair_and_empty_output(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        old_output = (old / "target").readlink()
        new = old.with_name("new")
        new_output = old_output.with_name("new")
        lease = build_folders.lease_path(old)
        lock = old.with_suffix(".lock")
        self.assertTrue(lease.is_file())
        self.assertTrue(lock.is_file())
        self.assertEqual(list(old_output.iterdir()), [])
        output_lease, output_lock = self.add_ended_output_pair(old, old_output)

        result = self.command(self.root, [sys.executable, str(WORKTREES), "move", str(old), "demo", "new"])

        self.assertEqual((result.returncode, result.stdout), (0, f"{new}\n"), result.stderr)
        for path in (old, old_output, lease, lock, output_lease, output_lock):
            self.assertFalse(os.path.lexists(path), str(path))
        self.assertEqual((new / "target").readlink(), new_output)
        self.assertTrue(new_output.is_dir())

    def test_managed_move_refuses_a_held_lock_or_live_lease_at_the_old_name(self) -> None:
        self.layout_fixture()
        for blocking_path in ("checkout", "output"):
            for evidence in ("lock", "live owner", "unreadable owner"):
                with self.subTest(path=blocking_path, evidence=evidence):
                    unit = f"demo-{blocking_path}-{evidence.replace(' ', '-')}"
                    old = self.make_layout(unit, "old")
                    old_output = (old / "target").readlink()
                    checkout_lease = build_folders.lease_path(old)
                    checkout_lock = old.with_suffix(".lock")
                    output_lease, output_lock = self.add_ended_output_pair(old, old_output)
                    lease = checkout_lease if blocking_path == "checkout" else output_lease
                    lock = checkout_lock if blocking_path == "checkout" else output_lock
                    if evidence == "live owner":
                        fields = cast(dict[str, object], json.loads(lease.read_text()))
                        fields["pid"] = os.getpid()
                        _ = fields.pop("released", None)
                        _ = lease.write_text(json.dumps(fields))
                    elif evidence == "unreadable owner":
                        _ = lease.write_text("{")
                    sidecars = (checkout_lease, checkout_lock, output_lease, output_lock)
                    originals = {path: (path.stat().st_ino, path.read_bytes()) for path in sidecars}
                    with lock.open("rb") as descriptor:
                        if evidence == "lock":
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        result = self.command(self.root,
                            [sys.executable, str(WORKTREES), "move", str(old), unit, "new"])

                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("the build folder lock is held. Rerun when idle", result.stderr)
                    self.assertTrue(old.is_dir())
                    self.assertEqual((old / "target").readlink(), old_output)
                    self.assertTrue(old_output.is_dir())
                    self.assertFalse(os.path.lexists(old.with_name("new")))
                    self.assertFalse(os.path.lexists(old_output.with_name("new")))
                    self.assertEqual({path: (path.stat().st_ino, path.read_bytes()) for path in sidecars}, originals)

    def test_managed_move_takes_a_nonempty_output_to_a_free_name(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        old_output = (old / "target").readlink()
        _ = (old_output / "artifact").write_text("warm output\n")
        identity = worktree_records.FolderIdentity.read(old_output)
        new = old.with_name("new")
        new_output = old_output.with_name("new")
        sidecars = self.add_ended_output_pair(old, old_output)

        result = self.command(self.root, [sys.executable, str(WORKTREES), "move", str(old), "demo", "new"])

        self.assertEqual((result.returncode, result.stdout), (0, f"{new}\n"), result.stderr)
        self.assertTrue(identity.matches(new_output))
        self.assertEqual((new / "target").readlink(), new_output)
        self.assertEqual((new_output / "artifact").read_text(), "warm output\n")
        for path in (old, old_output, build_folders.lease_path(old), old.with_suffix(".lock"), *sidecars):
            self.assertFalse(os.path.lexists(path), str(path))

    def test_managed_move_reports_a_nonempty_output_it_cannot_move(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        old_output = (old / "target").readlink()
        _ = (old_output / "old-artifact").write_text("old output\n")
        new = old.with_name("new")
        new_output = old_output.with_name("new")
        new_output.mkdir()
        _ = (new_output / "new-artifact").write_text("new output\n")

        result = self.command(self.root, [sys.executable, str(WORKTREES), "move", str(old), "demo", "new"])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"kept for a manual removal list: {old_output}", result.stderr)
        self.assertEqual((old_output / "old-artifact").read_text(), "old output\n")
        self.assertEqual((new_output / "new-artifact").read_text(), "new output\n")
        self.assertEqual((new / "target").readlink(), new_output)
        for path in (old, build_folders.lease_path(old), old.with_suffix(".lock")):
            self.assertFalse(os.path.lexists(path), str(path))

    def test_managed_move_retries_after_an_interrupted_sidecar_removal(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        old_output = (old / "target").readlink()
        lease = build_folders.lease_path(old)
        lock = old.with_suffix(".lock")
        new = old.with_name("new")
        new_output = old_output.with_name("new")
        unlink = os.unlink

        def interrupt_lock_removal(path: str | Path, *, dir_fd: int | None = None) -> None:
            if dir_fd is not None and path == lock.name and os.path.samestat(os.fstat(dir_fd), old.parent.stat()):
                raise KeyboardInterrupt("stop during old lock removal")
            unlink(path, dir_fd=dir_fd)

        with patch.dict(os.environ, self.environment, clear=True):
            with (patch.object(os, "unlink", side_effect=interrupt_lock_removal),
                  self.assertRaisesRegex(KeyboardInterrupt, "stop during old lock removal")):
                _ = worktrees.move_worktree(old, "origin", "demo", "new")
            self.assertFalse(os.path.lexists(old))
            self.assertFalse(os.path.lexists(lease))
            self.assertTrue(lock.is_file())
            self.assertEqual(worktrees.move_worktree(old, "origin", "demo", "new"), new)
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)
        for path in (old, old_output, lease):
            self.assertFalse(os.path.lexists(path), str(path))
        self.assertTrue(lock.is_file())
        self.assertEqual((new / "target").readlink(), new_output)
        self.assertTrue(new_output.is_dir())

    def test_move_retry_keeps_replacement_output_sidecars(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        output = (old / "target").readlink()
        _ = (output / "artifact").write_text("warm")
        sidecars = self.add_ended_output_pair(old, output)
        new = old.with_name("new")
        release = build_folders.HeldFolderRemovalLease.release_moved_sidecars

        def interrupt(lease: build_folders.HeldFolderRemovalLease,
                      expected: dict[str, build_folders.SidecarIdentity]) -> None:
            if lease.folder == output:
                raise InterruptedError("stop before release")
            release(lease, expected)

        with patch.dict(os.environ, self.environment, clear=True), build_folders.independent_publications():
            with (patch.object(build_folders.HeldFolderRemovalLease, "release_moved_sidecars", interrupt),
                  self.assertRaisesRegex(InterruptedError, "stop before release")):
                _ = worktrees.move_worktree(old, "origin", "demo", "new")
            self.assertFalse(output.exists())
            for path in sidecars:
                replacement = path.with_name(path.name + ".replacement")
                _ = replacement.write_bytes(path.read_bytes())
                _ = replacement.replace(path)
            saved = [path.stat() for path in sidecars]
            self.assertEqual(worktrees.move_worktree(old, "origin", "demo", "new"), new)
            self.assertTrue(all(os.path.samestat(before, path.stat()) for before, path in zip(saved, sidecars)))
        self.assertEqual((new / "target/artifact").read_text(), "warm")

    def test_move_retry_keeps_an_empty_replacement_output_and_its_sidecars(self) -> None:
        self.layout_fixture()
        for name, nonempty in (("empty", False), ("warm", True)):
            with self.subTest(output=name):
                unit = f"demo-{name}"
                old = self.make_layout(unit, name)
                output = (old / "target").readlink()
                if nonempty:
                    _ = (output / "artifact").write_text("warm")
                names = self.add_ended_output_pair(old, output)
                release = build_folders.HeldFolderRemovalLease.release_moved_sidecars

                def interrupt(lease: build_folders.HeldFolderRemovalLease,
                              expected: dict[str, build_folders.SidecarIdentity]) -> None:
                    if lease.folder == output:
                        raise InterruptedError("stop before release")
                    release(lease, expected)

                new = old.with_name(f"new-{name}")
                with patch.dict(os.environ, self.environment, clear=True), build_folders.independent_publications():
                    with (patch.object(build_folders.HeldFolderRemovalLease, "release_moved_sidecars", interrupt),
                          self.assertRaisesRegex(InterruptedError, "stop before release")):
                        _ = worktrees.move_worktree(old, "origin", unit, new.name)
                    self.assertFalse(output.exists())
                    output.mkdir()
                    for path in names:
                        replacement = path.with_name(path.name + ".replacement")
                        _ = replacement.write_bytes(path.read_bytes())
                        _ = replacement.replace(path)
                    saved = {path: path.stat() for path in (output, *names)}
                    self.assertEqual(worktrees.move_worktree(old, "origin", unit, new.name), new)
                    for path, identity in saved.items():
                        self.assertTrue(os.path.samestat(identity, path.stat()), str(path))
                    self.assertEqual(list(output.iterdir()), [])
                if nonempty:
                    self.assertEqual((new / "target/artifact").read_text(), "warm")

    def test_move_retry_after_relocation_keeps_replacement_output(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "old")
        output = (old / "target").readlink()
        new = old.with_name("new")
        with patch.dict(os.environ, self.environment, clear=True), build_folders.independent_publications():
            sidecars = self.add_ended_output_pair(old, output)
            contents = [path.read_bytes() for path in sidecars]
            with (patch.object(worktrees, "ensure_target_link", side_effect=InterruptedError("stop after relocation")),
                  self.assertRaisesRegex(InterruptedError, "stop after relocation")):
                _ = worktrees.move_worktree(old, "origin", "demo", "new")
            record = worktrees.move_file(old)
            self.assertEqual(worktrees.read_move(record).stage, worktrees.MoveStage.RELOCATED)
            self.assertFalse(output.exists())
            output.mkdir()
            for path, content in zip(sidecars, contents):
                _ = path.write_bytes(content)
            saved = {path: path.stat() for path in (output, *sidecars)}
            self.assertEqual(worktrees.move_worktree(old, "origin", "demo", "new"), new)
            self.assertEqual(worktrees.read_move(record).stage, worktrees.MoveStage.FINISHED)
            for path, identity in saved.items():
                self.assertTrue(os.path.samestat(identity, path.stat()), str(path))

    def test_move_translates_the_old_folder_and_its_child_without_a_link(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        (old / "child").mkdir()
        new = self.trees / "origin/fixture-unit/demo"
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            self.assertFalse(os.path.lexists(old))
            self.assertEqual(worktrees.moved_launch_folder(old), new)
            self.assertEqual(worktrees.moved_launch_folder(old / "child"), new / "child")
            self.assertTrue((new / "child").is_dir())

    def test_saved_path_follows_two_completed_moves(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        (old / "child").mkdir()
        with patch.dict(os.environ, self.environment, clear=True):
            middle = worktrees.move_worktree(old, "origin", "fixture-unit", "first")
            new = worktrees.move_worktree(middle, "origin", "fixture-unit", "second")
            self.assertFalse(os.path.lexists(old))
            self.assertFalse(os.path.lexists(middle))
            self.assertEqual(worktree_records.resolve_saved_path(old / "child"), new / "child")
            self.assertEqual(worktree_records.resolve_saved_path(middle), new)
            self.assertEqual(worktree_records.resolve_saved_path(new), new)

    def test_unit_folder_rename_records_both_absent_checkout_paths(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.trees / "origin/fixture-unit/edit"
        sibling = old.with_name("test")
        _ = self.add_linked_tree(main, old, "edit")
        _ = self.add_linked_tree(main, sibling, "test")
        new = old.parent.with_name("renamed-unit") / old.name
        projects = self.home / ".claude/projects"
        shown = self.root / "session-root/fixture-unit"
        temp = shown / f"unit/tmp/claude-{os.getuid()}"
        for checkout in (old, sibling):
            name = worktree_links.project_folder(checkout)
            project = projects / name
            project.mkdir(parents=True)
            _ = (project / "conversation.jsonl").write_text(checkout.name)
            tasks = temp / name / "fixture-id/tasks"
            tasks.mkdir(parents=True)
            _ = (tasks / "task.output").write_text(checkout.name)
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            with rename.hold_copy_allocations(), rename.hold_outputs():
                rename.finish()
            for former in (old, sibling):
                current = new.with_name(former.name)
                self.assertFalse(os.path.lexists(former))
                self.assertEqual(worktree_records.resolve_saved_path(former), current)
                self.assertEqual(self.git(current, "branch", "--show-current"), former.name)
                self.assertFalse(os.path.lexists(projects / worktree_links.project_folder(former)))
                project = projects / worktree_links.project_folder(current)
                self.assertFalse(project.is_symlink())
                self.assertEqual((project / "conversation.jsonl").read_text(), former.name)
                self.assertFalse(os.path.lexists(temp / worktree_links.project_folder(former)))
                new_tasks = temp / worktree_links.project_folder(current) / "fixture-id/tasks"
                self.assertEqual((new_tasks / "task.output").read_text(), former.name)
        self.assertEqual(list(shown.parent.iterdir()), [shown])

    def replace_with_copy(self, checkout: Path) -> Path:
        """Put a copy with the same Git registration at the checkout name. Return the checked folder."""
        saved = self.root / "saved-checkout"
        _ = checkout.rename(saved)
        _ = shutil.copytree(saved, checkout, symlinks=True)
        _ = (checkout / "other.txt").write_text("other work")
        return saved

    def check_replacement_stays(self, old: Path, new: Path, saved: Path) -> None:
        self.assertEqual((old / "other.txt").read_text(), "other work")
        self.assertFalse(os.path.lexists(new))
        self.assertFalse((saved / "other.txt").exists())
        self.assertIn(f"worktree {old}\n", self.git(self.home / "rust/origin", "worktree", "list", "--porcelain"))

    def test_move_keeps_a_checkout_that_replaced_the_checked_one(self) -> None:
        self.layout_fixture()
        old = self.add_linked_tree(self.migration_main(), self.trees / "legacy", "legacy")
        new = self.trees / "origin/fixture-unit/demo"
        check = worktrees._check_linked_move  # pyright: ignore[reportPrivateUsage]
        saved: list[Path] = []

        def replace_after_check(source: Path, target: Path, git_entry: Path) -> None:
            check(source, target, git_entry)
            saved.append(self.replace_with_copy(old))

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_check_linked_move", replace_after_check),
              self.assertRaisesRegex(OSError, f"{re.escape(str(old))}: the move source changed")):
            _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
        self.check_replacement_stays(old, new, *saved)

    def test_unit_rename_keeps_a_checkout_that_replaced_the_checked_one(self) -> None:
        self.layout_fixture()
        old = self.trees / "origin/fixture-unit/edit"
        _ = self.add_linked_tree(self.migration_main(), old, "edit")
        new = old.parent.with_name("renamed-unit") / old.name
        open_move = worktrees._open_move  # pyright: ignore[reportPrivateUsage]
        saved: list[Path] = []

        def replace_after_plan(move: worktrees.WorktreeMove, *, existing: worktree_links.ExistingProjectFolder
                               ) -> worktrees.MoveJournal:
            journal = open_move(move, existing=existing)
            saved.append(self.replace_with_copy(old))
            return journal

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_open_move", replace_after_plan)):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            with (self.assertRaisesRegex(OSError, f"{re.escape(str(old))}: the move source changed"),
                  rename.hold_copy_allocations(), rename.hold_outputs()):
                rename.finish()
        self.check_replacement_stays(old, new, *saved)

    def add_worktree_that_git_cannot_repair(self, main: Path) -> None:
        """Make `git worktree repair` exit 1 for the repository because of another worktree."""
        other = self.add_linked_tree(main, self.trees / "other", "other")
        (other / ".git").unlink()
        (other / ".git").mkdir()
        result = subprocess.run(["git", "-C", str(main), "worktree", "repair"], env=self.environment,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)

    def assert_registered(self, main: Path, checkout: Path, former: Path) -> None:
        listed = self.git(main, "worktree", "list", "--porcelain")
        self.assertIn(f"worktree {checkout}\n", listed)
        self.assertNotIn(f"worktree {former}\n", listed)
        self.assertEqual(self.git(checkout, "rev-parse", "--show-toplevel"), str(checkout))

    def test_another_broken_worktree_does_not_stop_a_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        self.add_worktree_that_git_cannot_repair(main)
        old = self.add_linked_tree(main, self.trees / "legacy", "legacy")
        new = self.trees / "former/legacy"
        edit = self.add_linked_tree(main, self.trees / "origin/fixture-unit/edit", "edit")
        renamed = self.trees / "origin/renamed-unit/edit"
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.relocate_linked_checkout(old, new, worktrees.FolderIdentity.read(old), timeout=30)
            self.assert_registered(main, new, old)
            rename = worktrees.unit_folder_rename(edit, renamed)
            assert rename is not None
            with rename.hold_copy_allocations(), rename.hold_outputs():
                rename.finish()
        self.assert_registered(main, renamed, edit)

    def test_an_unfinished_repair_puts_the_checkout_and_its_registration_back(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.trees / "legacy"
        _ = self.git(main, "worktree", "add", "--relative-paths", "-b", "legacy", str(old))
        new = self.trees / "former/legacy"
        # Git writes the registration first. It then cannot write this pointer, which is wrong from the new path.
        (old / ".git").chmod(0o444)
        with patch.dict(os.environ, self.environment, clear=True):
            identity = worktrees.FolderIdentity.read(old)
            with self.assertRaisesRegex(worktrees.Refused, "Git did not repair this linked worktree"):
                worktrees.relocate_linked_checkout(old, new, identity, timeout=30)
            self.assertFalse(os.path.lexists(new))
            self.assertTrue(identity.matches(old))
            self.assert_registered(main, old, new)
            (old / ".git").chmod(0o644)
            worktrees.relocate_linked_checkout(old, new, identity, timeout=30)
        self.assertTrue(identity.matches(new))
        self.assert_registered(main, new, old)

    def test_an_error_after_the_rename_does_not_skip_the_git_repair(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "legacy", "legacy")
        new = self.trees / "former/legacy"
        rename_checked = build_folders.rename_checked

        def fail_after_rename(source: Path, destination: Path, identity: tuple[int, int]) -> None:
            rename_checked(source, destination, identity)
            raise OSError("fixture sync failure")

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(build_folders, "rename_checked", fail_after_rename)):
            worktrees.relocate_linked_checkout(old, new, worktrees.FolderIdentity.read(old), timeout=30)
        self.assert_registered(main, new, old)

    def test_unit_rename_repairs_git_after_a_stop_before_the_repair(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.trees / "origin/fixture-unit/edit"
        old.parent.mkdir(parents=True)
        _ = self.git(main, "worktree", "add", "--relative-paths", "-b", "edit", str(old))
        new = self.trees / "origin/renamed-unit" / old.name
        with patch.dict(os.environ, self.environment, clear=True):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            with rename.hold_copy_allocations(), rename.hold_outputs():
                with (patch.object(worktrees, "_repair_linked_checkout", side_effect=SystemExit(91)),
                      self.assertRaises(SystemExit)):
                    rename.finish()
                self.assertTrue(new.is_dir())
                rename.finish()
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)
        self.assertEqual(self.git(new, "branch", "--show-current"), "edit")
        self.assertIn(f"worktree {new}\n", self.git(main, "worktree", "list", "--porcelain"))

    def test_move_makes_the_checks_of_git_worktree_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        for name in ("gitlink", "modules", "locked", "unregistered", "occupied"):
            with self.subTest(name=name), patch.dict(os.environ, self.environment, clear=True):
                old = self.add_linked_tree(main, self.trees / name, name)
                new = self.trees / "origin/fixture-unit" / name
                entry = git_files.at(old).git_dir
                reason = "cannot move a worktree that contains submodules"
                match name:
                    case "gitlink":
                        tip = self.git(old, "rev-parse", "HEAD")
                        _ = self.git(old, "update-index", "--add", "--cacheinfo", f"160000,{tip},sub")
                    case "modules":
                        (entry / "modules").mkdir()
                    case "locked":
                        _ = self.git(main, "worktree", "lock", "--reason", "in use", str(old))
                        reason = "locked held"
                    case "unregistered":
                        _ = (entry / "gitdir").write_text(f"{self.root / 'elsewhere/.git'}\n")
                        reason = "Git does not register this linked worktree"
                    case _:
                        _ = self.git(main, "worktree", "add", "-b", "former", str(new))
                        _ = new.rename(self.root / "former")
                        reason = "Git already registers the move destination"
                with self.assertRaisesRegex((ValueError, OSError), reason):
                    _ = worktrees.move_worktree(old, "origin", "fixture-unit", name)
                self.assertTrue((old / "code.txt").is_file())
                self.assertFalse(os.path.lexists(new))

    def test_unit_rename_keeps_only_the_live_directors_project_folders(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.trees / "origin/fixture-unit/edit"
        new = old.parent.with_name("renamed-unit") / old.name
        sibling = old.with_name("test")
        projects = self.home / ".claude/projects"
        temp = self.root / f"session-root/fixture-unit/unit/tmp/claude-{os.getuid()}"
        for checkout in (old, sibling):
            _ = self.add_linked_tree(main, checkout, checkout.name)
            for root in (projects, temp):
                folder = root / worktree_links.project_folder(checkout)
                folder.mkdir(parents=True)
                _ = (folder / "data").write_text(checkout.name)
        director = worktree_links.SessionStart("director", 102, (old,))
        other = worktree_links.SessionStart("director", 103, (old,))
        opened = temp / worktree_links.project_folder(old) / "data"
        uses = tmp_sweep.ProcessUsesKnown([(str(opened), director.pid, tmp_sweep.HOLDS_FILE)])
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(tmp_sweep, "lsof_paths", return_value=uses),
              patch.object(tmp_sweep, "process_paths", return_value=uses),
              patch.object(worktree_links, "live_session_starts") as starts):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            with rename.hold_copy_allocations(), rename.hold_outputs():
                starts.return_value = worktree_links.SessionStarts((director, other), ())
                with self.assertRaisesRegex(ValueError, "live session director"):
                    rename.finish(director_pids=frozenset({director.pid}))
                self.assertFalse(new.parent.exists())
                for checkout in (old, sibling):
                    self.assertEqual(self.git(checkout, "branch", "--show-current"), checkout.name)
                    for root in (projects, temp):
                        self.assertEqual((root / worktree_links.project_folder(checkout) / "data").read_text(), checkout.name)
                starts.return_value = worktree_links.SessionStarts((director,), ())
                rename.finish(director_pids=frozenset({director.pid}))
        for checkout in (old, sibling):
            current = new.with_name(checkout.name)
            self.assertFalse(os.path.lexists(checkout))
            self.assertEqual(self.git(current, "branch", "--show-current"), checkout.name)
            for root in (projects, temp):
                kept, absent = (checkout, current) if checkout == old else (current, checkout)
                folder = root / worktree_links.project_folder(kept)
                self.assertFalse(folder.is_symlink())
                self.assertEqual((folder / "data").read_text(), checkout.name)
                self.assertFalse(os.path.lexists(root / worktree_links.project_folder(absent)))

        for root in (projects, temp):
            folder = root / worktree_links.project_folder(new)
            folder.mkdir()
            _ = (folder / "data").write_text("new session")
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktree_links, "live_session_starts", return_value=worktree_links.SessionStarts((), ())),
              patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
            reverse = worktrees.unit_folder_rename(new, old)
            assert reverse is not None
            with reverse.hold_copy_allocations(), reverse.hold_outputs():
                reverse.finish()
        self.assertEqual(self.git(old, "branch", "--show-current"), old.name)
        self.assertFalse(os.path.lexists(new))
        for root in (projects, temp):
            for checkout, content in ((old, old.name), (new, "new session")):
                folder = root / worktree_links.project_folder(checkout)
                self.assertFalse(folder.is_symlink())
                self.assertEqual((folder / "data").read_text(), content)

    def test_unit_move_refuses_when_descendant_holds_move_lease(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "edit")
        output = (old / "target").readlink()
        child = output / "child"
        child.mkdir()
        new = old.parent.with_name("renamed") / old.name
        with patch.dict(os.environ, self.environment, clear=True):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None

            def move() -> None:
                with rename.hold_copy_allocations(), rename.hold_outputs():
                    rename.finish()

            with (build_folders.hold_path_changes((child,)),
                  self.assertRaises(build_folders.PublicationNameHeld)):
                Context().run(move)
        self.assertTrue(old.is_dir())
        self.assertTrue(child.is_dir())
        self.assertFalse(new.parent.exists())
        self.assertFalse(output.parent.with_name("renamed").exists())

    def test_moved_output_retires_legacy_sidecars(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "edit")
        old_output = (old / "target").readlink()
        _ = (old_output / "artifact").write_text("warm output\n")
        output_identity = worktree_records.FolderIdentity.read(old_output)
        output_sidecars = self.add_ended_output_pair(old, old_output)
        new = old.parent.with_name("renamed") / old.name
        new_output = old_output.parent.with_name("renamed") / old_output.name
        with patch.dict(os.environ, self.environment, clear=True):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            with rename.hold_copy_allocations(), rename.hold_outputs():
                rename.finish()
            self.assertEqual(worktree_records.resolve_saved_path(old), new)

        self.assertTrue(output_identity.matches(new_output))
        self.assertEqual((new_output / "artifact").read_text(), "warm output\n")
        self.assertEqual((new / "target").readlink(), new_output)
        for path in (old, old_output, build_folders.lease_path(old), old.with_suffix(".lock"), *output_sidecars):
            self.assertFalse(os.path.lexists(path), str(path))

    def test_unit_rename_reserves_transcript_names_before_moving_checkout_and_output(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "edit")
        output = (old / "target").readlink()
        new = old.parent.with_name("renamed") / old.name
        new_output = output.parent.with_name("renamed") / output.name
        temp = self.root / f"session-root/demo/claude-{os.getuid()}"
        former_project = temp / worktree_links.project_folder(old)
        current_project = temp / worktree_links.project_folder(new)
        former_project.mkdir(parents=True)
        with patch.dict(os.environ, self.environment, clear=True):
            rename = worktrees.unit_folder_rename(old, new)
            assert rename is not None
            names = build_folders.path_change_names((current_project,))
            self.assertEqual(len(names), 1)
            with (build_folders.hold_publication_names(names, borrow=False),
                  build_folders.independent_publications(), self.assertRaises(build_folders.PublicationNameHeld),
                  patch.object(build_folders, "unit_allocation_lock") as allocation):
                with rename.hold_copy_allocations(), rename.hold_outputs():
                    rename.finish()
            allocation.assert_not_called()
        self.assertTrue(old.is_dir())
        self.assertTrue(output.is_dir())
        self.assertTrue(former_project.is_dir())
        self.assertFalse(new.exists())
        self.assertFalse(new_output.exists())

    def test_unit_rename_keeps_sidecars_until_it_verifies_the_moved_output(self) -> None:
        self.layout_fixture()
        old = self.make_layout("demo", "edit")
        new = old.parent.with_name("renamed") / old.name
        output = (old / "target").readlink()
        destination = output.parent.with_name("renamed") / output.name
        sidecars = self.add_ended_output_pair(old, output)
        journal = self.root / "rename.json"
        _ = journal.write_text(json.dumps({"kind": "rename", "source": str(old), "destination": str(new)}))
        retained = self.root / "retained-output"
        release = build_folders.HeldFolderRemovalLease.release_moved_sidecars

        def stop_before_release(lease: build_folders.HeldFolderRemovalLease,
                                expected: dict[str, build_folders.SidecarIdentity]) -> None:
            if lease.folder == output:
                raise InterruptedError("stop before retiring the old output")
            release(lease, expected)

        def rename() -> None:
            transaction = worktrees.unit_folder_rename(old, new)
            assert transaction is not None
            with transaction.hold_copy_allocations(), transaction.hold_outputs(journal=journal):
                transaction.finish()

        with patch.dict(os.environ, self.environment, clear=True):
            with (patch.object(build_folders.HeldFolderRemovalLease, "release_moved_sidecars", stop_before_release),
                  self.assertRaisesRegex(InterruptedError, "stop before retiring")):
                rename()
            _ = destination.rename(retained)
            with self.assertRaisesRegex(ValueError, "output from the rename journal is missing"):
                rename()
            destination.mkdir()
            with self.assertRaisesRegex(ValueError, "output differs from the rename journal"):
                rename()
            self.assertTrue(all(path.is_file() for path in sidecars))
            destination.rmdir()
            _ = retained.rename(destination)
            rename()
        self.assertTrue(all(path.is_file() for path in sidecars))

    def test_move_retry_refuses_a_real_folder_at_the_old_path(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        new = self.trees / "origin/fixture-unit/demo"
        with patch.dict(os.environ, self.environment, clear=True):
            with (patch.object(worktrees, "_update_worktree_staff", side_effect=InterruptedError("stop after move")),
                  self.assertRaisesRegex(InterruptedError, "stop after move")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertFalse(os.path.lexists(old))
            old.mkdir()
            _ = (old / "keep").write_text("keep this folder\n")
            with self.assertRaisesRegex(FileExistsError, "the former worktree path is occupied"):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertEqual((old / "keep").read_text(), "keep this folder\n")
            self.assertEqual(self.git(new, "branch", "--show-current"), "legacy")

    def test_read_move_accepts_the_legacy_linked_stage(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        with patch.dict(os.environ, self.environment, clear=True):
            _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            path = worktrees.move_file(old)
            journal = replace(worktrees.read_move(path), stage=worktrees.MoveStage.RELOCATED)
            worktrees.write_move(journal)
            contents = path.read_text()
            self.assertIn('"stage": "relocated"', contents)
            _ = path.write_text(contents.replace('"stage": "relocated"', '"stage": "linked"', 1))
            self.assertEqual(worktrees.read_move(path), journal)

    def test_move_across_a_bind_mount_starts_or_resumes_a_copy(self) -> None:
        unshare, mount, shell = shutil.which("unshare"), shutil.which("mount"), shutil.which("sh")
        if sys.platform != "linux" or not unshare or not mount or not shell:
            self.skipTest("Linux bind mounts require unshare and mount")
        self.layout_fixture()
        source, mounted = self.root / "source", self.root / "mount"
        source.mkdir()
        mounted.mkdir()
        python = CHECKOUT / "scripts/lib/py"
        result = self.command(self.root, [
            unshare, "--map-root-user", "--mount", "--propagation", "private",
            shell, "-c", '"$1" --bind "$2" "$3" || exit 77; shift 3; exec "$@"', "bind-fixture",
            mount, str(source), str(mounted), str(python), "-c", BIND_MOVES,
            str(self.repository), str(mounted), str(self.trees), str(self.root / "build"), str(self.proc),
        ])
        if result.returncode == 77 or "unshare failed: Operation not permitted" in result.stderr:
            self.skipTest("the kernel does not permit a private bind mount")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_move_refuses_a_numbered_build_copy_before_reading_its_journal(self) -> None:
        self.layout_fixture()
        old = self.add_linked_tree(self.repository, self.root / "build/hana/startup/1", "numbered-copy")
        with patch.dict(os.environ, self.environment, clear=True):
            with self.assertRaisesRegex(ValueError, "cannot move numbered build copy"):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertFalse(worktrees.move_folder().exists())
            journal = worktrees.move_file(old)
            journal.parent.mkdir(parents=True)
            _ = journal.write_text("unreadable move record")
            with self.assertRaisesRegex(ValueError, "cannot move numbered build copy"):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
        self.assertFalse(old.is_symlink())
        self.assertEqual(journal.read_text(), "unreadable move record")

    def test_rows_126_127_128_moves_refuse_a_former_fixed_folder(self) -> None:
        self.layout_fixture()
        with patch.dict(os.environ, self.environment, clear=True):
            for row in (126, 127, 128):
                with self.subTest(row=row):
                    old = self.trees / f"old-{row}"
                    if row == 127:
                        _ = self.git(self.root, "clone", str(self.repository), str(old))
                    else:
                        _ = self.add_linked_tree(self.repository, old, f"move-{row}")
                    former = self.root / f"former-build-{row}"
                    with patch.object(build_folders, "build_root", return_value=former):
                        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="verify") as fixed:
                            _ = (fixed / "artifact").write_text("fixed output")
                    nested = old / "former-build"
                    _ = former.rename(nested)
                    new = self.trees / "origin/fixture-unit" / f"new-{row}"
                    with patch.object(worktrees, "_worktree_copy_required", return_value=row == 126):
                        if row == 127:
                            move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", f"new-{row}",
                                                          worktrees.MoveOutput.LIVE_UNIT)
                            _ = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
                        with self.assertRaisesRegex((ValueError, OSError, worktrees.Refused), "fixed build folder"):
                            _ = worktrees.move_worktree(old, "origin", "fixture-unit", f"new-{row}")
                    self.assertEqual((nested / fixed.relative_to(former) / "artifact").read_text(), "fixed output")
                    self.assertFalse(new.exists())

    def test_move_writes_the_checkout_record_before_deferring_the_output(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        with config.open("a") as handle:
            _ = handle.write("repo_word.origin=claude\n")
        legacy = self.root / "build/claude/scratch"
        legacy.mkdir(parents=True)
        old = self.trees / "legacy"
        self.make(old, "legacy")
        new = self.trees / "claude/fixture-unit/demo"
        with patch.dict(os.environ, self.environment, clear=True), redirect_stdout(StringIO()):
            prior = worktree_records.read_record(worktree_records.record_file(old))
            self.assertEqual(worktrees.move_worktree(old, "claude", "fixture-unit", "demo"), new)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(old))
            self.assertFalse(worktree_records.record_file(old).exists())
            record = worktree_records.read_record(worktree_records.record_file(new))
            self.assertEqual(record, replace(prior, path=str(new), layout=worktree_records.UnassignedOutput()))
            self.assertFalse(os.path.lexists(new / "target"))
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.RELOCATED)
            legacy.rmdir()
            self.assertEqual(worktrees.move_worktree(old, "claude", "fixture-unit", "demo"), new)
            layout = worktrees.output_record("claude", "fixture-unit", "demo")
            self.assertEqual(worktrees.worktree_output(new), layout)
            self.assertEqual((new / "target").readlink(), layout.output)

    def test_record_branch_repairs_an_empty_branch(self) -> None:
        tree = self.trees / "legacy"
        self.make(tree, "legacy")
        _ = self.git(tree, "tag", "legacy")
        with patch.dict(os.environ, self.environment, clear=True):
            prior = worktree_records.read_record(worktree_records.record_file(tree))
            worktrees.write_record(replace(prior, branch=""))
        result = self.command(self.root, [sys.executable, str(WORKTREES), "record-branch", str(tree)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "branch '' -> 'legacy'\n")
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktree_records.checkout_record(tree), replace(prior, branch="legacy"))

    def test_record_branch_refuses_an_unrecorded_or_detached_checkout(self) -> None:
        unrecorded = self.command(self.root, [sys.executable, str(WORKTREES), "record-branch", str(self.repository)])
        self.assertEqual(unrecorded.returncode, 1, unrecorded.stdout + unrecorded.stderr)
        self.assertIn("no worktree record for this checkout", unrecorded.stderr)
        tree = self.trees / "legacy"
        self.make(tree, "legacy")
        _ = self.git(tree, "switch", "--detach")
        with patch.dict(os.environ, self.environment, clear=True):
            record = worktree_records.record_file(tree)
            before = record.read_bytes()
        result = self.command(self.root, [sys.executable, str(WORKTREES), "record-branch", str(tree)])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("the checkout has no branch (detached HEAD)", result.stderr)
        self.assertEqual(record.read_bytes(), before)

    def test_record_branch_uses_the_checkout_git_directory(self) -> None:
        tree = self.trees / "legacy"
        self.make(tree, "legacy")
        foreign = self.root / "foreign"
        _ = self.git(self.root, "clone", str(self.origin), str(foreign))
        command = [sys.executable, str(WORKTREES), "record-branch", str(tree)]
        with patch.dict(os.environ, self.environment, clear=True):
            prior = worktree_records.read_record(worktree_records.record_file(tree))
            worktrees.write_record(replace(prior, branch=""))
            with worktrees.move_lock(), self.assertRaises(worktrees.WorktreeMoveLockHeld):
                worktrees.sync_worktree_branch(tree, "legacy")
            with self.assertRaisesRegex(ValueError, "expected branch 'main', found 'legacy'"):
                worktrees.sync_worktree_branch(tree, "main")
            with patch.dict(self.environment, {"GIT_DIR": str(foreign / ".git")}):
                result = self.command(self.root, command)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "branch '' -> 'legacy'\n")
            self.assertEqual(worktree_records.checkout_record(tree), prior)

            mismatch = replace(prior, branch="", repo=str(foreign))
            worktrees.write_record(mismatch)
            result = self.command(self.root, command)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("checkout does not belong to the recorded repository", result.stderr)
            self.assertEqual(worktree_records.checkout_record(tree), mismatch)

    def test_move_publishes_the_checkout_record_before_the_relocated_stage(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        tip = self.commit(old, "code.txt", "landed\n")
        _ = self.git(self.repository, "push", "origin", "legacy:main")
        new = self.trees / "origin/fixture-unit/demo"
        write_move = worktrees.write_move

        def stop_after_relocated(journal: worktrees.MoveJournal) -> None:
            write_move(journal)
            if journal.stage is worktrees.MoveStage.RELOCATED:
                raise InterruptedError("stop after RELOCATED")

        with patch.dict(os.environ, self.environment, clear=True):
            prior = worktree_records.read_record(worktree_records.record_file(old))
            prior = replace(prior, merge_branch="main")
            worktrees.write_record(prior)
            with (patch.object(worktrees, "write_move", stop_after_relocated),
                  self.assertRaisesRegex(InterruptedError, "stop after RELOCATED")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.RELOCATED)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(old))
            self.assertFalse(worktree_records.record_file(old).exists())
            self.assertEqual(worktree_records.checkout_record(new), replace(prior, path=str(new)))
            result, = worktrees.end_landed(self.repository, "main")
            self.assertIsInstance(result, worktrees.Kept)
            self.assertEqual(result.path, new)
            self.assertEqual(self.git(new, "rev-parse", "refs/heads/legacy"), tip)
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)

    def test_migration_recovers_the_branch_of_a_managed_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        new = self.trees / "origin/fixture-unit/source"
        prior = worktrees.new_record(old, "", main, self.git(old, "rev-parse", "HEAD"), "", "")
        command = self.migration_command("--all")
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(prior)
            with (patch.object(worktrees, "_publish_move_source", side_effect=InterruptedError("before relocation")),
                  self.assertRaisesRegex(InterruptedError, "before relocation")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "source")
            journal_path = worktrees.move_file(old)
            planned = worktrees.read_move(journal_path)
            self.assertTrue(planned.require_branch)
            kept = self.command(self.root, command)
            self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
            self.assertIn(f"keep {old}: resume the pending managed move", kept.stdout)
            self.assertEqual(worktrees.read_move(journal_path), planned)
            self.assertFalse(new.exists())

            with (patch.object(worktrees, "_relocate_worktree_records", side_effect=InterruptedError("before record")),
                  self.assertRaisesRegex(InterruptedError, "before record")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "source")
            planned = worktrees.read_move(journal_path)
            self.assertEqual(planned.stage, worktrees.MoveStage.PLANNED)
            self.assertIsNone(worktree_records.checkout_record(new))
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(old))
        self.assertTrue(new.is_dir())

        _ = self.git(new, "switch", "--detach")
        refused = self.command(self.root, command)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("the checkout has no branch (detached HEAD)", refused.stderr)
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.read_move(journal_path), planned)
            self.assertEqual(worktree_records.checkout_record(old), prior)
            self.assertIsNone(worktree_records.checkout_record(new))

        _ = self.git(new, "switch", "source")
        result = self.command(self.root, command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"resume {old} -> {new}", result.stdout)
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.read_move(journal_path).stage, worktrees.MoveStage.FINISHED)
            self.assertIsNone(worktree_records.checkout_record(old))
            self.assertEqual(worktree_records.checkout_record(new), replace(
                prior, path=str(new), branch="source", layout=worktrees.output_record("origin", "fixture-unit", "source")))

    def test_migration_continues_after_a_detached_managed_move(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        independent = self.add_linked_tree(main, self.trees / "independent", "independent")
        new = self.trees / "origin/fixture-unit/source"
        independent_destination = new.with_name("independent")
        names = self.root / "list"
        _ = names.write_text(f"{independent} fixture-unit independent\n")
        with patch.dict(os.environ, self.environment, clear=True):
            with (patch.object(worktrees, "_relocate_worktree_records", side_effect=InterruptedError("before record")),
                  self.assertRaisesRegex(InterruptedError, "before record")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "source")
            journal = worktrees.move_file(old)
            before = journal.read_bytes()
        _ = self.git(new, "switch", "--detach")

        result = self.command(self.root, self.migration_command("--all", "--list", names))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{new}: the checkout has no branch (detached HEAD)", result.stderr)
        self.assertEqual(journal.read_bytes(), before)
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(independent))
        self.assertTrue(independent_destination.is_dir())
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertIsNone(worktree_records.checkout_record(new))
            self.assertEqual(worktree_records.read_record(worktree_records.record_file(independent_destination)).branch, "independent")

    def test_cleanup_keeps_a_branch_registered_at_a_different_worktree_path(self) -> None:
        old, branch = self.trees / "legacy", "legacy"
        self.make(old, branch)
        tip = self.commit(old, "code.txt", "landed\n")
        self.publish(old, branch)
        _ = self.git(self.repository, "push", "origin", f"{branch}:main")
        new = self.trees / "new"
        _ = self.git(self.repository, "worktree", "move", str(old), str(new))
        self.assertFalse(os.path.lexists(old))

        with patch.dict(os.environ, self.environment, clear=True):
            record = worktree_records.read_record(worktree_records.record_file(old))
            worktrees.write_record(replace(record, merge_branch="main"))
            result, = worktrees.end_landed(self.repository, "main")
            assert isinstance(result, worktrees.Kept), result
            self.assertIn(str(new), result.reason)
            self.assertTrue(worktree_records.record_file(old).is_file())
        self.assertEqual(self.git(new, "rev-parse", f"refs/heads/{branch}"), tip)
        self.assertEqual(self.git(self.repository, "ls-remote", "--heads", "origin", branch),
                         f"{tip}\trefs/heads/{branch}")

    def test_move_retries_an_unverified_copy_stage_without_removing_it(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        _ = self.git(old, "switch", "--detach")
        new = self.trees / "origin/fixture-unit/demo"
        notices = StringIO()
        with (patch.dict(os.environ, self.environment, clear=True), redirect_stderr(notices),
              patch.object(worktrees, "_worktree_copy_required", return_value=True)):
            move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "demo", worktrees.MoveOutput.LIVE_UNIT)
            partial = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
            partial.staging.mkdir(parents=True)
            _ = (partial.staging / "code.txt").write_text("partial copy\n")
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            completed = worktrees.read_move(worktrees.move_file(old))
        self.assertNotEqual(completed.copy_tag, partial.copy_tag)
        self.assertEqual(completed.stage, worktrees.MoveStage.FINISHED)
        self.assertFalse(completed.require_branch)
        self.assertEqual(git_files.current_branch(new), "")
        self.assertTrue(partial.source.matches(completed.backup))
        self.assertEqual((new / "code.txt").read_text(), "base\n")
        self.assertEqual((partial.staging / "code.txt").read_text(), "partial copy\n")
        self.assertIn(f"{partial.staging} (worktrees, a prior move left an unverified stage)", notices.getvalue())

    def test_move_repairs_a_relative_git_pointer(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        _ = self.git(self.repository, "worktree", "add", "--relative-paths", "-b", "legacy", str(old))
        original = git_files.at(old)
        new = self.trees / "origin/fixture-unit/demo"
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
        self.assertEqual(git_files.at(new).git_dir, original.git_dir)
        self.assertEqual(self.git(new, "branch", "--show-current"), "legacy")
        self.assertIn(f"worktree {new}\n", self.git(self.repository, "worktree", "list", "--porcelain"))

    def test_copy_move_repairs_a_relative_git_pointer(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        _ = self.git(self.repository, "worktree", "add", "--relative-paths", "-b", "legacy", str(old))
        original = git_files.at(old)
        pointer = Path((old / ".git").read_text().strip().removeprefix("gitdir: "))
        self.assertFalse(pointer.is_absolute())
        new = self.trees / "origin/fixture-unit/demo"
        self.assertFalse((new / pointer).resolve().exists())
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_worktree_copy_required", return_value=True)):
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            completed = worktrees.read_move(worktrees.move_file(old))
        self.assertEqual(git_files.at(new).git_dir, original.git_dir)
        self.assertEqual(self.git(new, "branch", "--show-current"), "legacy")
        self.assertIn(f"worktree {new}", self.git(self.repository, "worktree", "list", "--porcelain"))
        self.assertEqual((completed.backup / ".git").read_text(), f"gitdir: {pointer}\n")

    def test_first_copy_move_holds_new_stage_names_through_final_journal(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        saved: list[worktrees.MoveJournal] = []
        write_move = worktrees.write_move

        def check_final_hold(journal: worktrees.MoveJournal) -> None:
            if journal.stage is worktrees.MoveStage.FINISHED:
                for path in (journal.staging, journal.backup):
                    names = build_folders.publication_names((path,))
                    self.assertTrue(names)
                    with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                            names, borrow=False):
                        self.fail(f"{path}: the move released the publication hold.")
                saved.append(journal)
            write_move(journal)

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_worktree_copy_required", side_effect=[False, True]),
              patch.object(worktrees, "write_move", check_final_hold)):
            _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertEqual(saved, [worktrees.read_move(worktrees.move_file(old))])

    def test_copy_move_holds_scratch_and_session_names_before_source_locks(self) -> None:
        self.layout_fixture()
        lock_source = build_folders.hold_move_name
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktrees, "_worktree_copy_required", return_value=True)):
            for root in (self.root / "scratch", self.root / "session-root"):
                with self.subTest(root=root):
                    root.mkdir()
                    short = root.name
                    old = self.add_linked_tree(self.repository, root / short, short)
                    new = self.trees / "origin/fixture-unit" / short
                    move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", short,
                                                  worktrees.MoveOutput.LIVE_UNIT)
                    journal = worktrees._open_move(move, require_branch=True)  # pyright: ignore[reportPrivateUsage]
                    observed: list[Path] = []

                    def check_before_lock(path: Path, lock_root: Path) -> object:
                        if path == old:
                            for changed in (old, journal.backup):
                                name = build_folders.PublicationName(root, changed)
                                with (self.assertRaises(build_folders.PublicationNameHeld),
                                      build_folders.hold_publication_names((name,), borrow=False)):
                                    self.fail(f"{changed}: no move hold.")
                            observed.append(path)
                        return lock_source(path, lock_root)

                    with patch.object(build_folders, "hold_move_name", side_effect=check_before_lock):
                        self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", short), new)
                    self.assertEqual(observed, [old])
                    self.assertTrue(journal.backup.is_dir())

    @contextmanager
    def stage_copy(self, command: str) -> Generator[tuple[Path, Path]]:
        """Give a source and a stage for one copy command. The source holds each kind of metadata."""
        folder = self.trees / command
        source, stage = folder / "source", folder / "stage"
        (source / "nested").mkdir(parents=True)
        _ = self.git(source, "init", "-q")
        (source / "nested/run").touch(mode=0o500)
        (source / "nested/link").symlink_to("run")
        os.link(source / "nested/run", source / "second")
        if command in ("rsync", "copytree-target"):
            (source / "target").mkdir()
            (source / "target/tracked").touch()
            _ = self.git(source, "add", "-f", "target/tracked")
            (source / "target/output").touch()
        if sys.platform == "linux":
            for name in ("", "nested", "nested/run"):
                (source / name).chmod(0o700)
                os.setxattr(source / name, "user.fixture", b"kept")
        (source / "nested/run").chmod(0o540)
        source.chmod(0o751)
        for number, path in enumerate([*sorted(source.rglob("*"), reverse=True), source]):
            os.utime(path, ns=(10 ** 18 + number * 10 ** 9 + 123, 10 ** 18 + number * 10 ** 9 + 456),
                     follow_symlinks=False)
        platform = SimpleNamespace(platform="darwin" if command.startswith("copytree") else "linux")
        with patch.dict(os.environ, self.environment, clear=True), patch.object(worktrees, "sys", platform):
            yield source, stage

    @staticmethod
    def stage_copy_commands() -> tuple[str, ...]:
        return (*(("cp", "rsync") if sys.platform == "linux" else ()), "copytree", "copytree-target")

    @staticmethod
    def metadata(folder: Path) -> dict[str, object]:
        def one(path: Path) -> object:
            status = path.lstat()
            attributes = ([(name, os.getxattr(path, name, follow_symlinks=False))
                           for name in os.listxattr(path, follow_symlinks=False)] if sys.platform == "linux" else [])
            return (status.st_mode, status.st_mtime_ns, path.readlink() if path.is_symlink() else None, attributes)
        return {str(path.relative_to(folder)): one(path) for path in (folder, *folder.rglob("*"))}

    def test_stage_copy_keeps_the_metadata_of_the_source(self) -> None:
        for command in self.stage_copy_commands():
            with self.subTest(command=command), self.stage_copy(command) as (source, stage):
                _ = worktrees._copy_worktree_source(source, stage)  # pyright: ignore[reportPrivateUsage]
                expected = self.metadata(source)
                _ = expected.pop("target/output", None)
                self.assertEqual(self.metadata(stage), expected)
                if not command.startswith("copytree"):
                    self.assertTrue((stage / "second").samefile(stage / "nested/run"))

    def test_stage_copy_refuses_a_folder_that_took_the_stage_name(self) -> None:
        for command in self.stage_copy_commands():
            with self.subTest(command=command), self.stage_copy(command) as (source, stage):
                stage.mkdir()
                _ = (stage / "work").write_text("kept\n")
                with self.assertRaises(FileExistsError):
                    _ = worktrees._copy_worktree_source(source, stage)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual([path.name for path in stage.iterdir()], ["work"])

    def test_stage_copy_writes_only_in_the_stage_that_it_made(self) -> None:
        for command in self.stage_copy_commands():
            with self.subTest(command=command), self.stage_copy(command) as (source, stage):
                retired = stage.with_name("retired")

                def replace_stage_before(copy: Callable[..., object], source: Path = source, stage: Path = stage,
                                         retired: Path = retired) -> Callable[..., object]:
                    def run(first: object, *others: object, **options: object) -> object:
                        words = cast(list[object], first) if isinstance(first, list) else [first, *others]
                        if words[0] in ("cp", "rsync", source):
                            # rsync refuses a /proc path. A Mac path names the folder that took the stage name.
                            self.assertEqual(words[-1], ".")
                            _ = stage.rename(retired)
                            stage.mkdir()
                            _ = (stage / "work").write_text("kept\n")
                        return copy(first, *others, **options)
                    return run

                with (patch.object(subprocess, "run", replace_stage_before(subprocess.run)),
                      patch.object(shutil, "copytree", replace_stage_before(shutil.copytree))):
                    made = worktrees._copy_worktree_source(source, stage)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual([path.name for path in stage.iterdir()], ["work"])
                self.assertTrue(made.matches(retired))
                self.assertFalse(made.matches(stage))

    @unittest.skipUnless(sys.platform == "linux", "The tracked target copy uses rsync on Linux.")
    def test_rsync_and_git_keep_the_prefix_after_the_parent_exits(self) -> None:
        self.layout_fixture()
        source = self.trees / "legacy"
        source.mkdir(parents=True)
        _ = self.git(source, "init", "-q")
        (source / "target").mkdir()
        (source / "target" / "tracked").touch()
        _ = self.git(source, "add", "-f", "target/tracked")
        stage = source.with_name("stage")
        for child, command, names in (
            ("rsync", "worktrees._copy_worktree_source(source, stage)", (source, stage)),
            ("git", "build_copies._git(source, 'checkout', 'fixture')", (source,)),
            ("git", "copies.git(source, 'checkout', 'fixture')", (source,)),
        ):
            with self.subTest(command=command), tempfile.TemporaryDirectory(dir=self.root) as directory:
                tools = Path(directory)
                ready, resume = tools / "ready", tools / "resume"
                for fifo in (ready, resume):
                    os.mkfifo(fifo)
                executable = tools / child
                _ = executable.write_text('#!/bin/sh\nprintf "ready\\n" > "$CHILD_READY"\n'
                                          + 'read -r answer < "$CHILD_RESUME"\nprintf "done\\n" > "$CHILD_READY"\n')
                executable.chmod(0o700)
                environment = {**self.environment, "PATH": str(tools) + os.pathsep + self.environment["PATH"],
                               "CHILD_READY": str(ready), "CHILD_RESUME": str(resume)}
                if run := build_folders.active_test_run_folder():
                    environment[build_folders.TEST_RUN_FOLDER_ENV] = str(run)
                if module := os.environ.get(build_folders.GATE_MODULE_TEMP_DIR):
                    environment[build_folders.GATE_MODULE_TEMP_DIR] = module
                launch = ("from pathlib import Path\nimport sys\n"
                          + "from scripts.worktree import worktrees\nfrom scripts.lib import build_copies, build_folders, conf_fixture\n"
                          + "from scripts.copies import copies\nsource, stage, home = map(Path, sys.argv[1:])\n"
                          + "with conf_fixture.host_account_home(home), build_folders.host_publications():\n    " + command)
                home = self.root / "host-home"
                with ExitStack() as scope:
                    ready_fd = os.open(ready, os.O_RDWR)
                    _ = scope.callback(os.close, ready_fd)
                    resume_fd = os.open(resume, os.O_RDWR)
                    _ = scope.callback(os.close, resume_fd)
                    with subprocess.Popen([sys.executable, "-c", launch, str(source), str(stage), str(home)],
                                          env=environment) as parent:
                        try:
                            self.assertTrue(select([ready_fd], [], [], 10)[0])
                            self.assertEqual(os.read(ready_fd, 64), b"ready\n")
                            parent.kill()
                            _ = parent.wait(timeout=10)
                            with (patch.dict(os.environ, environment, clear=True), conf_fixture.host_account_home(home),
                                  build_folders.host_publications()):
                                for path in names:
                                    checked = build_folders.path_change_names((path,))
                                    self.assertTrue(checked)
                                    with (self.assertRaises(build_folders.PublicationNameHeld),
                                          build_folders.hold_publication_names(checked, borrow=False)):
                                        self.fail(f"{path}: the child lost its hold")
                        finally:
                            _ = os.write(resume_fd, b"continue\n")
                            if parent.returncode == -signal.SIGKILL:
                                self.assertTrue(select([ready_fd], [], [], 10)[0])
                                self.assertEqual(os.read(ready_fd, 64), b"done\n")

    def test_copy_move_keeps_tracked_target_files_and_leaves_artifacts_in_backup(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        target = old / "target"
        (target / "nested").mkdir(parents=True)
        _ = (target / "nested/.gitkeep").write_text("tracked\n")
        literal = "target/nested/[keep]\\hint"
        _ = (old / literal).write_text("literal file name\n")
        _ = self.git(old, "add", "-f", "target/nested/.gitkeep", f":(literal){literal}")
        _ = self.git(old, "commit", "-m", "Track a placeholder")
        _ = (target / "nested/.gitkeep").write_text("local edit\n")
        _ = (target / "nested/artifact").write_text("warm\n")
        _ = (target / "untracked").symlink_to("nested")
        new = self.trees / "origin/fixture-unit/demo"
        notices = StringIO()
        with (patch.dict(os.environ, self.environment, clear=True), redirect_stderr(notices),
              patch.object(worktrees, "_worktree_copy_required", return_value=True)):
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            completed = worktrees.read_move(worktrees.move_file(old))
        self.assertEqual(completed.stage, worktrees.MoveStage.FINISHED)
        self.assertFalse((new / "target").is_symlink())
        self.assertEqual((new / "target/nested/.gitkeep").read_text(), "local edit\n")
        self.assertEqual((new / literal).read_text(), "literal file name\n")
        self.assertFalse((new / "target/nested/artifact").exists())
        self.assertFalse(os.path.lexists(new / "target/untracked"))
        self.assertEqual((completed.backup / "target/nested/artifact").read_text(), "warm\n")
        self.assertIn(f"{completed.backup / 'target'} (worktrees, the checkout's earlier Cargo target)",
                      notices.getvalue())
        self.assertIn(f"{new / 'target'} (worktrees, Git tracks the checkout's target)", notices.getvalue())
        with patch.dict(os.environ, self.environment, clear=True):
            record = worktree_records.read_record(worktree_records.record_file(new))
            self.assertIsInstance(record.layout, worktree_records.UnassignedOutput)

    @unittest.skipUnless(sys.platform == "linux", "requires /proc")
    def test_direct_copy_move_refuses_a_source_in_use_before_copying(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        nested = old / "nested"
        nested.mkdir()
        new = self.trees / "origin/fixture-unit/demo"
        copy = worktrees._copy_worktree_source  # pyright: ignore[reportPrivateUsage]
        with patch.dict(os.environ, self.environment, clear=True):
            with patch.object(worktrees, "_worktree_copy_required", return_value=False):
                move = worktrees.WorktreeMove(old, new, "origin", "fixture-unit", "demo", worktrees.MoveOutput.LIVE_UNIT)
                _ = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
            with (patch.object(worktrees, "_worktree_copy_required", return_value=True),
                  patch.object(worktrees, "_copy_worktree_source", wraps=copy) as copy_source):
                busy = scratch.busy_path(old)
                for lock, error, reason in (
                    (old.with_suffix(".lock"), ValueError, "the build folder lock is held. Rerun when idle"),
                    (busy, worktree_records.Refused, f"{re.escape(str(busy))} held"),
                ):
                    with self.subTest(lock=lock), lock.open("a+b") as handle:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        with self.assertRaisesRegex(error, reason):
                            _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")

                with self.process_in(nested) as pid:
                    with self.assertRaisesRegex(worktree_records.Refused, f"pids {pid}"):
                        _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
                copy_source.assert_not_called()
                self.assertTrue(old.is_dir() and not old.is_symlink())
                self.assertFalse(os.path.lexists(new))
                self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)

    def test_direct_copy_move_finds_a_working_directory_through_a_bind_mount(self) -> None:
        self._check_process_use_through_bind_mount(holds_file=False)

    def test_direct_copy_move_finds_an_open_file_through_a_bind_mount(self) -> None:
        self._check_process_use_through_bind_mount(holds_file=True)

    def _check_process_use_through_bind_mount(self, *, holds_file: bool) -> None:
        unshare, mount, shell = shutil.which("unshare"), shutil.which("mount"), shutil.which("sh")
        if sys.platform != "linux" or not unshare or not mount or not shell:
            self.skipTest("Linux bind mounts require unshare and mount")
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        (old / "nested").mkdir()
        _ = (old / "nested/work").write_text("work")
        alias = self.root / "bind alias"
        alias.mkdir()
        nested = alias / "legacy/nested"
        if holds_file:
            expected = nested / "work"
            child_code = "import os, sys; fd = os.open(sys.argv[1], os.O_RDWR); print(f'fd/{fd}', flush=True); sys.stdin.read()"
            cwd, child_args = self.root, [str(expected)]
        else:
            expected = nested
            child_code = "import sys; print('cwd', flush=True); sys.stdin.read()"
            cwd, child_args = nested, []
        python = CHECKOUT / "scripts/lib/py"
        result = self.command(self.root, [
            unshare, "--map-root-user", "--mount", "--propagation", "private",
            shell, "-c", '"$1" --bind "$2" "$3" || exit 77; shift 3; exec "$@"', "bind-fixture",
            mount, str(self.trees), str(alias), str(python), "-c", BIND_WORKTREE_USE,
            str(old), str(self.proc), str(cwd), str(expected), child_code, *child_args,
        ])
        if result.returncode == 77 or "unshare failed: Operation not permitted" in result.stderr:
            self.skipTest("the kernel does not permit a private bind mount")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_copy_move_preserves_a_destination_created_before_publication(self) -> None:
        self.layout_fixture()
        old = self.add_linked_tree(self.migration_main(), self.trees / "legacy", "legacy")
        new = self.trees / "origin/fixture-unit/demo"
        rename = build_folders.rename_checked
        occupants: list[worktrees.FolderIdentity] = []

        def create_competing_directory(path: Path, target: Path, expected: tuple[int, int]) -> None:
            rename(path, target, expected)
            if path == old:
                planned = worktrees.read_move(worktrees.move_file(old))
                self.assertEqual(target, planned.backup)
                self.assertTrue(planned.source.matches(target))
                self.assertFalse(old.exists())
                new.mkdir()
                occupants.append(worktrees.FolderIdentity.read(new))

        with (patch.dict(os.environ, self.environment, clear=True),
              build_folders.independent_publications(),
              patch.object(worktrees, "_worktree_copy_required", return_value=True)):
            with (patch.object(build_folders, "rename_checked", create_competing_directory),
                  self.assertRaisesRegex(FileExistsError, f"{re.escape(str(new))}: worktree destination already exists")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            occupant, = occupants
            self.assertTrue(occupant.matches(new))
            self.assertEqual(list(new.iterdir()), [])
            journal = worktrees.read_move(worktrees.move_file(old))
            self.assertEqual(journal.stage, worktrees.MoveStage.PLANNED)
            self.assertTrue(journal.source.matches(journal.backup))
            self.assertTrue(journal.destination.matches(journal.staging))
            new.rmdir()
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            self.assertTrue(journal.destination.matches(new))
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(old))
            self.assertTrue(new.is_dir())

    def test_move_reuses_an_empty_output_and_reports_a_target_at_an_occupied_output(self) -> None:
        self.layout_fixture()
        for name, occupied in (("empty", False), ("occupied", True)):
            with self.subTest(name=name):
                old = self.trees / name
                self.make(old, name)
                target = old / "target"
                target.mkdir()
                _ = (target / "artifact").write_text("warm")
                inode = target.stat().st_ino
                output = self.root / "build/origin/fixture-unit" / name
                output.mkdir(parents=True)
                if occupied:
                    _ = (output / "other").write_text("keep")
                notices = StringIO()
                with patch.dict(os.environ, self.environment, clear=True), redirect_stderr(notices):
                    moved = worktrees.move_worktree(old, "origin", "fixture-unit", name)
                self.assertEqual((moved / "target").readlink(), output)
                if occupied:
                    saved, = moved.parent.glob(".saved-target-*")
                    self.assertEqual((saved / "target").stat().st_ino, inode)
                    self.assertEqual((saved / "target/artifact").read_text(), "warm")
                    self.assertEqual((output / "other").read_text(), "keep")
                    self.assertFalse((output / "artifact").exists())
                    self.assertIn(f"kept for a manual removal list: {saved} (worktrees, the checkout's earlier Cargo target)",
                                  notices.getvalue())
                else:
                    self.assertEqual(output.stat().st_ino, inode)
                    self.assertEqual((output / "artifact").read_text(), "warm")
                    self.assertEqual(list(moved.parent.glob(".saved-target-*")), [])

    def test_move_saves_the_target_when_its_output_rename_crosses_devices(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        target = old / "target"
        target.mkdir()
        _ = (target / "artifact").write_text("warm")
        inode = target.stat().st_ino
        output = self.root / "build/origin/fixture-unit/demo"
        notices = StringIO()
        rename = os.rename

        def rename_with_cross_device_target(source: Path, destination: str | Path, *,
                                           src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
            if dst_dir_fd is not None and source.name == "target":
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            rename(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with (patch.dict(os.environ, self.environment, clear=True), redirect_stderr(notices),
              patch.object(os, "rename", side_effect=rename_with_cross_device_target)):
            new = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
        saved, = new.parent.glob(".saved-target-*")
        self.assertEqual((saved / "target").stat().st_ino, inode)
        self.assertEqual((saved / "target/artifact").read_text(), "warm")
        self.assertEqual((new / "target").readlink(), output)
        self.assertEqual(list(output.iterdir()), [])
        self.assertIn(f"kept for a manual removal list: {saved} (worktrees, the checkout's earlier Cargo target)",
                      notices.getvalue())

    def test_target_fallback_holds_the_saved_name_before_creation(self) -> None:
        self.layout_fixture()
        checkout = self.trees / "origin/demo/edit"
        self.make(checkout, "edit")
        target = checkout / "target"
        target.mkdir()
        output = self.root / "build/origin/demo/edit"
        output.mkdir(parents=True)
        (output / "occupied").touch()
        mkdir = os.mkdir
        saved: list[Path] = []

        def check_hold(path: str | os.PathLike[str], mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            path = Path(path)
            if path.name.startswith(".saved-target-"):
                self.assertFalse(path.exists())
                names = (build_folders.PublicationName(self.trees, path),)
                with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                        names, borrow=False):
                    self.fail("The saved target name is free.")
                saved.append(path)
            mkdir(path, mode, dir_fd=dir_fd)

        with (patch.dict(os.environ, self.environment, clear=True), patch.object(os, "mkdir", check_hold)):
            worktrees.ensure_target_link(checkout, output)
        self.assertEqual(len(saved), 1)
        self.assertTrue((saved[0] / "target").is_dir())

    def test_move_preserves_the_old_target_when_the_output_is_a_symlink(self) -> None:
        self.layout_fixture()
        old = self.trees / "legacy"
        self.make(old, "legacy")
        target = old / "target"
        target.mkdir()
        _ = (target / "artifact").write_text("warm")
        endpoint = self.root / "other-output"
        endpoint.mkdir()
        output = self.root / "build/origin/fixture-unit/demo"
        output.parent.mkdir(parents=True)
        output.symlink_to(endpoint, target_is_directory=True)
        new = self.trees / "origin/fixture-unit/demo"
        with patch.dict(os.environ, self.environment, clear=True):
            with self.assertRaisesRegex(ValueError, "invalid worktree output"):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            with self.assertRaisesRegex(ValueError, "expected a real output folder"):
                worktrees.ensure_target_link(new, output)
        self.assertEqual((new / "target/artifact").read_text(), "warm")
        self.assertEqual(output.readlink(), endpoint)
        self.assertEqual(list(endpoint.iterdir()), [])

    def test_managed_move_reserves_transcript_names_before_moving_checkout(self) -> None:
        self.layout_fixture()
        old = self.trees / "fixture-unit-old"
        self.make(old, "fixture-branch")
        new = self.trees / "origin/fixture-unit/demo"
        temp = self.root / f"session-root/demo/claude-{os.getuid()}"
        former = temp / worktree_links.project_folder(old)
        current = temp / worktree_links.project_folder(new)
        former.mkdir(parents=True)
        with patch.dict(os.environ, self.environment, clear=True):
            names = build_folders.path_change_names((current,))
            self.assertEqual(len(names), 1)
            with (build_folders.hold_publication_names(names, borrow=False),
                  build_folders.independent_publications(), self.assertRaises(build_folders.PublicationNameHeld),
                  patch.object(build_folders, "hold_move_name") as legacy):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            legacy.assert_not_called()
            self.assertTrue(old.is_dir())
            self.assertTrue(former.is_dir())
            self.assertFalse(new.exists())
            self.assertFalse(current.exists())
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
        self.assertTrue(current.is_dir())

    def test_managed_move_rechecks_the_transcript_plan_before_the_source_lease(self) -> None:
        self.layout_fixture()
        old = self.trees / "fixture-unit-old"
        with build_folders.independent_publications():
            self.make(old, "fixture-branch")
        new = self.trees / "origin/fixture-unit/demo"
        temp = self.root / f"session-root/demo/claude-{os.getuid()}"
        former = temp / worktree_links.project_folder(old)
        plans = worktree_links.transcript_moves
        checks = 0

        def discover(
            source: Path, destination: Path, *,
            existing: worktree_links.ExistingProjectFolder = worktree_links.ExistingProjectFolder.REFUSE,
        ) -> worktree_links.TranscriptMoves:
            nonlocal checks
            checks += 1
            if checks == 3:
                former.mkdir(parents=True)
            return plans(source, destination, existing=existing)

        with (patch.dict(os.environ, self.environment, clear=True), build_folders.independent_publications()):
            with (patch.object(worktree_links, "transcript_moves", discover),
                  patch.object(build_folders, "hold_move_name") as lease,
                  self.assertRaisesRegex(worktrees.Refused, "transcript paths changed")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            lease.assert_not_called()
            self.assertTrue(old.is_dir())
            self.assertFalse(new.exists())
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
        self.assertTrue((temp / worktree_links.project_folder(new)).is_dir())

    def test_move_reuses_git_entry_and_finishes_after_transcript_conflict(self) -> None:
        self.layout_fixture()
        old = self.trees / "fixture-unit-old"
        self.make(old, "fixture-branch")
        checkout = git_files.at(old)
        berth = checkout.git_dir / "cargo-berth-worktree-id"
        _ = berth.write_text("fixture-id\n")
        _ = (old / "untracked.txt").write_text("preserved\n")
        new = self.trees / "origin/fixture-unit/demo"
        projects = self.home / ".claude/projects"
        other_projects = self.home / ".claude2/projects"
        old_project = worktree_links.project_folder(old)
        new_project = worktree_links.project_folder(new)
        (other_projects / new_project).mkdir(parents=True)
        with patch.dict(os.environ, self.environment, clear=True):
            snapshot = staff.snapshot()
            row = next(row for row in snapshot.rows if row.kind == "unit")
            transcript = f"{row.current_session}.jsonl"
            for root in (projects, other_projects):
                (root / old_project / "memory").mkdir(parents=True)
                _ = (root / old_project / transcript).write_text("{}\n")
                _ = (root / old_project / "memory/note.md").write_text("memory\n")
            _ = staff.set_worktree(row.id, staff.PresentWorktree(host_name(), old), expected=row.worktree)
            lock = checkout.git_dir / "locked"
            reason = f"staff:{row.id}"
            _ = self.git(old, "worktree", "lock", "--reason", reason, str(old))
            conflict = other_projects / new_project
            with self.assertRaisesRegex(ValueError, re.escape(str(conflict)) + ": existing transcript folder"):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertFalse(worktrees.move_file(old).exists())
            self.assertTrue(old.is_dir())
            self.assertFalse(os.path.lexists(new))
            self.assertTrue(conflict.is_dir())
            self.assertFalse(os.path.lexists(projects / new_project))
            for root in (projects, other_projects):
                self.assertEqual((root / old_project / transcript).read_bytes(), b"{}\n")
            self.assertEqual(lock.read_text().strip(), reason)
            self.assertEqual(staff.by_id(row.id), replace(row, worktree=staff.PresentWorktree(host_name(), old)))
            conflict.rmdir()
            prior_link = projects / new_project
            prior_link.symlink_to(old_project, target_is_directory=True)

            def fail_publication(_old: Path, _new: Path) -> str:
                for root in (projects, other_projects):
                    self.assertFalse(os.path.lexists(root / old_project))
                    self.assertFalse((root / new_project).is_symlink())
                    self.assertEqual((root / new_project / transcript).read_bytes(), b"{}\n")
                raise InterruptedError("stop after the transcript rename")

            with (patch.object(worktrees, "_update_worktree_staff", side_effect=fail_publication),
                  self.assertRaisesRegex(InterruptedError, "stop after the transcript rename")):
                _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
            self.assertTrue(worktrees.move_file(old).is_file())
            self.assertFalse(os.path.lexists(old))
            self.assertTrue(new.is_dir())
            self.assertEqual(prior_link.readlink(), Path(old_project))
            self.assertFalse(os.path.lexists(other_projects / new_project))
            for root in (projects, other_projects):
                self.assertEqual((root / old_project / transcript).read_bytes(), b"{}\n")
            publish = staff.set_worktree

            def publish_with_lock(identity: staff.StaffId, location: staff.PresentWorktree | staff.RemovedWorktree,
                                  *, expected: staff.PresentWorktree | staff.RemovedWorktree
                                  | staff.WorktreeUnfilled) -> staff.StaffRow:
                self.assertEqual(lock.read_text().strip(), reason)
                return publish(identity, location, expected=expected)

            with patch.object(staff, "set_worktree", publish_with_lock):
                self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            self.assertEqual(lock.read_text().strip(), reason)
            self.assertEqual(worktrees.move_worktree(old, "origin", "fixture-unit", "demo"), new)
            self.assertEqual(git_files.at(new).git_dir, checkout.git_dir)
            self.assertEqual(berth.read_text(), "fixture-id\n")
            self.assertEqual((new / "untracked.txt").read_text(), "preserved\n")
            self.assertEqual(self.git(new, "branch", "--show-current"), "fixture-branch")
            expected = staff.PresentWorktree(host_name(), new)
            member = staff.snapshot().unit_by_worktree(host_name(), new)
            assert member is not None
            self.assertEqual(member.worktree, expected)
            self.assertEqual(staff.snapshot().by_worktree(host_name(), new / "subfolder"), member)
            self.assertFalse(self.record_path(old).exists())
            layout = worktrees.output_record("origin", "fixture-unit", "demo")
            self.assertEqual(worktrees.worktree_output(new), layout)
            self.assertEqual((new / "target").readlink(), layout.output)
            for root in (projects, other_projects):
                self.assertFalse(os.path.lexists(root / old_project))
                self.assertFalse((root / new_project).is_symlink())
                self.assertEqual((root / new_project / transcript).read_bytes(), b"{}\n")
                self.assertEqual((root / new_project / "memory/note.md").read_bytes(), b"memory\n")
            self.assertEqual(shutdown_record.row_folder(member, staff.snapshot()), (host_name(), new))
            kind, environment, arguments = restart.session_launch(member.current_session, member.name)
            self.assertEqual(kind, "claude")
            self.assertEqual(arguments[:2], ["--resume", member.current_session])
            self.assertEqual((Path(environment["CLAUDE_CONFIG_DIR"]) / "projects" / new_project
                              / transcript).read_bytes(), b"{}\n")

            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(old))
            # Simulate a link from a move made before L696.
            old.symlink_to(new, target_is_directory=True)
            start = worktree_links.SessionStart("old-session", 102, (old / "subfolder",))
            current = worktree_links.SessionStart("new-session", 103, (new,))
            for evidence in (worktree_links.SessionStarts((start, current), ()),
                             worktree_links.SessionStarts((current,), ("registry unreadable",))):
                with patch.object(worktree_links, "live_session_starts", return_value=evidence):
                    first, = worktrees.old_worktree_links(remove_unused=True)
                self.assertEqual(first.sessions, (start,) if start in evidence.sessions else ())
                self.assertFalse(first.removed)
                self.assertTrue(old.is_symlink())
            move_lock = worktrees.move_lock

            @contextmanager
            def check_link_hold(*, create: bool = True) -> Generator[None]:
                require_prefix_before_legacy(old, new)
                with move_lock(create=create):
                    yield

            with (patch.object(worktree_links, "live_session_starts",
                               return_value=worktree_links.SessionStarts((current,), ())),
                  patch.object(worktrees, "move_lock", check_link_hold)):
                final, = worktrees.old_worktree_links(remove_unused=True)
            self.assertTrue(final.removed)
            self.assertFalse(os.path.lexists(old))

    def test_move_preserves_an_earlier_transcript_link(self) -> None:
        self.layout_fixture()
        old = self.trees / "fixture-unit-old"
        self.make(old, "fixture-branch")
        projects = self.home / ".claude/projects"
        earlier = projects / "earlier-project"
        earlier.mkdir(parents=True)
        path = earlier / "conversation.jsonl"
        _ = path.write_bytes(b"{}\n")
        link = projects / worktree_links.project_folder(old)
        link.symlink_to(earlier.name, target_is_directory=True)
        with patch.dict(os.environ, self.environment, clear=True):
            new = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
        self.assertEqual(link.readlink(), Path(earlier.name))
        self.assertEqual(path.read_bytes(), b"{}\n")
        self.assertFalse(os.path.lexists(projects / worktree_links.project_folder(new)))

    def test_move_refuses_a_live_session_at_the_transcript_source(self) -> None:
        self.layout_fixture()
        old = self.trees / "fixture-unit-old"
        self.make(old, "fixture-branch")
        new = self.trees / "origin/fixture-unit/demo"
        project = self.home / ".claude/projects" / worktree_links.project_folder(old)
        project.mkdir(parents=True)
        path = project / "conversation.jsonl"
        _ = path.write_bytes(b"{}\n")
        starts = worktree_links.SessionStarts((worktree_links.SessionStart("fixture-session", 102, (old,)),), ())
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(worktree_links, "live_session_starts", return_value=starts),
              self.assertRaisesRegex(ValueError, "live session fixture-session")):
            _ = worktrees.move_worktree(old, "origin", "fixture-unit", "demo")
        self.assertTrue(old.is_dir())
        self.assertFalse(os.path.lexists(new))
        self.assertEqual(path.read_bytes(), b"{}\n")
        self.assertFalse(os.path.lexists(project.with_name(worktree_links.project_folder(new))))

    def test_claude_moves_defer_output_until_a_retry_or_migration(self) -> None:
        self.layout_fixture()
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        with config.open("a") as handle:
            _ = handle.write("repo_word.claude_commands=claude\n")
        origin = self.root / "claude_commands.git"
        _ = self.git(self.root, "clone", "--bare", str(self.origin), str(origin))
        main = self.home / ".claude"
        _ = self.git(main, "init", "--initial-branch=main")
        _ = self.git(main, "remote", "add", "origin", str(origin))
        _ = self.git(main, "fetch", "origin")
        _ = self.git(main, "checkout", "-B", "main", "--track", "origin/main")
        _ = self.git(main, "remote", "set-head", "origin", "main")
        legacy = self.root / "build/claude/scratch"
        legacy.mkdir(parents=True)
        destinations = self.trees / "claude/fixture-unit"
        names = ("retry", "migrate")
        with patch.dict(os.environ, self.environment, clear=True):
            for name in names:
                old = self.add_linked_tree(main, self.trees / name, f"fixture-unit-{name}")
                new = destinations / name
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(worktrees.move_worktree(old, "claude", "fixture-unit", name), new)
                self.assertEqual(output.getvalue().strip(), f"defer output {new}: archive the old build root first")
                # Nate: "i don't want links at the old path".
                self.assertFalse(os.path.lexists(old))
                self.assertEqual(self.git(new, "branch", "--show-current"), f"fixture-unit-{name}")
                self.assertFalse(os.path.lexists(new / "target"))
                self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.RELOCATED)

            old = self.trees / "retry"
            new = destinations / "retry"
            self.assertIsInstance(worktrees.cleanup(new), worktrees.CleanupReady)
            removal = StringIO()
            with redirect_stderr(removal):
                worktrees.remove_git_checkout(new, main)
            self.assertIn(f"kept for a manual removal list: {new}", removal.getvalue())
            make = [sys.executable, str(WORKTREES), "make", "claude", "fixture-unit"]
            occupied = self.command(self.repository, [*make, "retry"])
            self.assertEqual(occupied.returncode, 1, occupied.stdout + occupied.stderr)
            self.assertIn("editable repository destination is occupied", occupied.stderr)
            # Both moved trees stay in use, so the idle-worktree refusal of make does not apply.
            in_use = checkout_safety.ProcessDirectoriesRead(tuple(
                checkout_safety.ProcessDirectory(42, destinations / name) for name in names))
            snapshot = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
            self.environment["CODEX_THREAD_ID"] = next(row.current_session for row in snapshot.rows
                                                        if row.name == "fixture-unit")
            with patch.object(checkout_safety, "process_directories", lambda: in_use):
                made = self.command(new, [*make, "another"])
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
            self.assertTrue((destinations / "another/target").is_symlink())

            legacy.rmdir()
            self.assertEqual(worktrees.move_worktree(old, "claude", "fixture-unit", "retry"), new)
            self.assertEqual((new / "target").readlink(), self.root / "build/claude/fixture-unit/retry")
            self.assertEqual(worktrees.read_move(worktrees.move_file(old)).stage, worktrees.MoveStage.FINISHED)
            self.assertFalse(os.path.lexists(destinations / "migrate/target"))
        empty = self.command(self.root, self.migration_command("--list", os.devnull))
        self.assertEqual(empty.returncode, 0, empty.stdout + empty.stderr)
        self.assertNotIn("resume ", empty.stdout)
        self.assertFalse(os.path.lexists(destinations / "migrate/target"))
        list_file = self.root / "moves"
        _ = list_file.write_text(f"{self.trees / 'migrate'} fixture-unit migrate\n")
        applied = self.command(self.root, self.migration_command("--list", list_file))
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertIn(f"resume {self.trees / 'migrate'} -> {destinations / 'migrate'}", applied.stdout)
        with patch.dict(os.environ, self.environment, clear=True):
            for name in names:
                new = destinations / name
                layout = worktrees.output_record("claude", "fixture-unit", name)
                self.assertEqual((new / "target").readlink(), layout.output)
                self.assertEqual(worktrees.worktree_output(new), layout)
                journal = worktrees.read_move(worktrees.move_file(self.trees / name))
                self.assertEqual(journal.stage, worktrees.MoveStage.FINISHED)

    def test_migration_keeps_a_planned_numbered_copy(self) -> None:
        self.layout_fixture()
        main = self.migration_main()
        with patch.dict(os.environ, self.environment, clear=True):
            copy = build_folders.copy_path("origin", "fixture-unit", 12)
            _ = self.add_linked_tree(main, copy, "numbered-copy")
            new = self.trees / "origin/fixture-unit/p12"
            move = worktrees.WorktreeMove(copy, new, "origin", "fixture-unit", "p12", worktrees.MoveOutput.LIVE_UNIT)
            journal = worktrees._open_move(move)  # pyright: ignore[reportPrivateUsage]
            record = worktrees.move_file(copy)
        command = self.migration_command("--all")
        for flags in (["--dry-run"], []):
            with self.subTest(flags=flags):
                result = self.command(self.root, [*command, *flags])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"keep {copy}: a numbered build copy; the build folder model owns it", result.stdout)
                self.assertNotIn(f"resume {copy} ->", result.stdout)
                if flags:
                    with patch.dict(os.environ, self.environment, clear=True):
                        self.assertEqual(worktrees.read_move(record), journal)
        self.assertFalse(copy.is_symlink())
        self.assertFalse(new.exists())
        self.assertFalse(record.exists())


class BranchOnlyDeletionTests(WorktreeLifecycleFixture):
    ref: str = "refs/heads/old"
    previews: Path = Path()
    log: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.previews = self.root / "previews"
        self.log = self.state / "discarded.log"
        _ = self.git(self.repository, "branch", "old")
        _ = self.git(self.repository, "push", "origin", self.ref)

    def run_branch(self, *args: str | Path) -> subprocess.CompletedProcess[str]:
        return self.command(self.repository, [sys.executable, str(WORKTREES), *map(str, args)])

    def preview_branch(self, *path: Path, origin: str | None = None) -> str:
        result = self.run_branch("branch-only-preview", *path, self.repository, self.ref, self.previews, "600")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fields = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual(fields["local_commit"], self.base)
        if not path:
            self.assertEqual(fields["origin_commit"], self.base if origin is None else origin)
        preview = cast(str, fields["preview_id"])
        confirmed = self.run_branch("confirm-deletion", self.previews, preview)
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        return preview

    def delete_branch(self, preview: str, *path: Path) -> subprocess.CompletedProcess[str]:
        return self.run_branch("delete-branch-only", self.previews, preview, *path, self.repository, self.ref)

    def check_tips(self, local: str, origin: str) -> None:
        for repo, tip in ((self.repository, local), (self.origin, origin)):
            self.assertEqual(self.git(repo, "for-each-ref", "--format=%(objectname)", self.ref), tip)

    def named_discard(self, *tips: str, branch: str = "old") -> subprocess.CompletedProcess[str]:
        _ = write_config_fixture(self.root / "settings/build_folders.conf",
                                 f"repo_word.claude_commands=claude\nmain_checkout.origin={self.repository}\n")
        return self.run_branch("finish", "--discard", "--repo", "origin", "--branch", branch,
                               *(arg for tip in tips for arg in ("--tip", tip)))

    def check_named_refusal(self, reason: str, branch: str = "old") -> None:
        before = self.repository_state()
        result = self.named_discard(self.base, branch=branch)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertEqual(self.repository_state(), before)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.git(self.repository, "for-each-ref", "refs/rescue/discarded"), "")

    def test_named_discard_checks_arguments_and_both_tips(self) -> None:
        args = ["--discard", "--repo=origin", "--branch=old", f"--tip={self.base}"]
        for flags in [args[:i] + args[i+1:] for i in range(len(args))] + [args + ["old"]]:
            with self.subTest(flags=flags):
                result = self.run_branch("finish", *flags)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("full commit id", self.named_discard(self.base[:12]).stderr)
        other = self.commit(self.repository, "later", "new work")
        for repo, place in ((self.repository, "local"), (self.origin, "origin")):
            with self.subTest(place=place):
                if repo == self.origin:
                    _ = self.git(self.repository, "push", "origin", f"{other}:{self.ref}")
                else:
                    _ = self.git(repo, "update-ref", self.ref, other)
                self.check_named_refusal(f"{place} tip")
                _ = self.git(repo, "update-ref", self.ref, self.base, other)
        self.check_named_refusal("no local or origin branch", "missing")

    def test_named_discard_protects_git_and_worktree_records(self) -> None:
        self.check_named_refusal("protected branch", "main")
        self.check_named_refusal("registered worktree", "integration")
        _ = self.git(self.origin, "symbolic-ref", "HEAD", self.ref)
        self.check_named_refusal("protected origin default")
        _ = self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        marker = self.repository / ".git/BISECT_START"
        _ = marker.write_text("old\n")
        self.check_named_refusal("Git operation")
        marker.unlink()
        updates = self.repository / ".git/rebase-merge/update-refs"
        updates.parent.mkdir()
        _ = updates.write_text(f"refs/heads/peer\n{self.base}\n{self.base}\n{self.ref}\n{self.base}\n{self.base}\n")
        self.check_named_refusal("rebase --update-refs")
        updates.unlink()
        updates.parent.rmdir()
        alternate = self.origin / "objects"
        with patch.dict(self.environment, {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(alternate)}):
            self.check_named_refusal("alternate object store")
        stores = self.repository / ".git/objects/info/alternates"
        _ = stores.write_text(f"{alternate}\n")
        self.check_named_refusal("alternate object store")
        stores.unlink()
        folder = self.root / "recorded"
        record = worktrees.new_record(folder, "old", self.repository, self.base, "fixture-unit", "main")
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(record)
            with self.subTest(condition="existing folder"):
                folder.mkdir()
                self.check_named_refusal("worktree record")
                folder.rmdir()
            with self.subTest(condition="MAKING without a folder"):
                worktrees.write_record(replace(record, stage=worktrees.MakeStage.MAKING))
                self.check_named_refusal("worktree record")
            with self.subTest(condition="Git still registers the missing detached worktree"):
                worktrees.write_record(record)
                _ = self.git(self.repository, "worktree", "add", "--detach", str(folder), self.base)
                shutil.rmtree(folder)
                self.check_named_refusal("worktree record")

    def test_named_discard_protects_staff_and_production_branches(self) -> None:
        path = Path(self.environment["STAFF_FILE"])
        original = staff.StaffSnapshot.decode(path.read_text())
        _ = path.write_text(replace(original, completeness=staff.StaffCompleteness.INCOMPLETE).encode())
        self.check_named_refusal("incomplete")
        _ = path.write_text(original.encode())
        for machine in ("mac", "natedev"):
            with self.subTest(machine=machine):
                self.migration_unit("keeper", staff.RemovedWorktree(machine, self.root / "gone", staff.ParkedBranch("old")))
                self.check_named_refusal("uses this unit branch")
                _ = path.write_text(original.encode())
        runner, = original.find(kind="showrunner")
        unit, = original.find(kind="unit")
        test_runner = replace(runner, kind="test_showrunner")
        parked = staff.RemovedWorktree(host_name(), self.root / "gone", staff.ParkedBranch("old"))
        test_unit = replace(unit, kind="test_unit", worktree=parked)
        _ = path.write_text(replace(original, rows=(test_runner, test_unit)).encode())
        self.check_named_refusal("uses this unit branch")
        present = replace(test_unit, worktree=staff.PresentWorktree(host_name(), self.repository))
        _ = path.write_text(replace(original, rows=(test_runner, present)).encode())
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(worktrees.new_record(self.repository, "old", self.origin,
                                                        self.base, present.name, "main"))
        self.check_named_refusal("uses this unit branch")
        self.record_path(self.repository).unlink()
        _ = path.write_text(original.encode())
        other = self.other_main()
        _ = self.git(other, "checkout", "-b", "old")
        document = other / "docs/production.md"
        document.parent.mkdir()
        _ = document.write_text("# Fixture production\n- **Merge branch:** old\n")
        _ = self.bind_showrunner_document(document)
        for kind in ("showrunner", "test_showrunner"):
            with self.subTest(kind=kind):
                if kind == "test_showrunner":
                    use_test_production(path)
                self.check_named_refusal("production merge branch")

    def test_both_discard_routes_refuse_a_present_unit_branch(self) -> None:
        from scripts.agents import remote

        other = self.other_main()
        _ = self.git(other, "checkout", "-b", "old")
        path = Path(self.environment["STAFF_FILE"])
        original = path.read_text()
        remote_state = self.root / "remote-records"
        tools = self.root / "fake-remote"
        tools.mkdir()
        ssh = tools / "ssh"
        _ = ssh.write_text("#!/bin/sh\nexport WORKTREES_STATE_DIR=" + shlex.quote(str(remote_state))
                           + '\nexec /bin/sh -c "$4"\n')
        ssh.chmod(0o755)
        self.environment["PATH"] = str(tools) + os.pathsep + self.environment["PATH"]
        for machine in (host_name(), remote.other_machine()):
            with self.subTest(machine=machine):
                preview = self.preview_branch()
                self.migration_unit("keeper", staff.PresentWorktree(machine, other))
                self.check_named_refusal("present worktree")
                result = self.delete_branch(preview)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("present worktree", result.stderr)
                self.check_tips(self.base, self.base)
                self.assertFalse(self.log.exists())
                _ = path.write_text(original)

        preview = self.preview_branch()
        self.migration_unit("keeper", staff.PresentWorktree(host_name(), other))
        changed = path.rename(self.root / "updated-staff")
        _ = path.write_text(original)
        hook = self.origin / "hooks/post-receive"
        _ = hook.write_text("#!/bin/sh\n" + shlex.join(["cp", str(changed), str(path)]) + "\n")
        hook.chmod(0o755)
        result = self.delete_branch(preview)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("present worktree", result.stderr)
        self.check_tips(self.base, "")

    def test_named_discard_protects_each_unit_in_a_running_group(self) -> None:
        from scripts.production import land_queue, land_runs, merge_group_record

        self.environment["GATE_STATE_DIR"] = str(self.root / "gate")
        other = self.commit(self.repository, "next", "other unit")
        with patch.dict(os.environ, self.environment, clear=True):
            members = [merge_group_record.Member(land_queue.BatchCommit(unit, "phase", tip), "", "", "", "", "")
                       for unit, tip in (("peer", other), ("old", self.base))]
            group = merge_group_record.create(members, merge_group_record.Pinned("integration", "fixture", {}, other, other))
            with land_runs.landing([other], group_id=group.group_id):
                self.check_named_refusal("unfinished merge group")
                record = land_runs.state_dir() / "groups" / f"{group.group_id}.json"
                saved = record.read_bytes()
                _ = record.write_text("broken")
                self.check_named_refusal("cannot read the merge group")
            self.check_named_refusal("cannot read the merge group")
            _ = record.write_bytes(saved)
            self.check_named_refusal("unfinished merge group", "peer-extra")
            for repo in (self.repository, self.origin):
                with self.subTest(repo=repo):
                    _ = self.git(repo, "update-ref", "refs/heads/unrelated", self.base)
                    self.check_named_refusal("unfinished merge group", "unrelated")
                    _ = self.git(repo, "update-ref", "-d", "refs/heads/unrelated", self.base)

    def test_named_discard_saves_each_tip_before_logging_and_removal(self) -> None:
        for case in ("local", "origin", "same", "different", "old record"):
            with self.subTest(case=case):
                self.setUp()
                folder = self.root / "gone"
                if case == "old record":
                    with patch.dict(os.environ, self.environment, clear=True):
                        worktrees.write_record(worktrees.new_record(folder, "old", self.repository,
                                                                    self.base, "fixture-unit", "main"))
                records = self.repository_state().records
                remote = self.base
                if case in ("different", "origin"):
                    remote = self.git(self.origin, "commit-tree", "main^{tree}", "-p", self.base, "-m", "Remote only")
                    _ = self.git(self.origin, "update-ref", self.ref, remote)
                if case == "local":
                    _ = self.git(self.origin, "update-ref", "-d", self.ref)
                if case == "origin":
                    _ = self.git(self.repository, "update-ref", "-d", self.ref)
                local = "-" if case == "origin" else self.base
                pushed = "-" if case == "local" else remote
                tips = sorted({local, pushed} - {"-"})
                line = f"branch=old local={local} origin={pushed}"
                _ = self.git(self.repository, "config", "branch.old.remote", "origin")
                hook = self.repository / ".git/hooks/reference-transaction"
                _ = hook.write_text(
                    "#!/bin/sh\n[ \"$1\" = prepared ] || exit 0\n"
                    + "while read before after ref; do\n"
                    + f"case $ref in refs/rescue/*) test ! -e {shlex.quote(str(self.log))} || exit 1;;\n"
                    + f"{self.ref}) grep -F {shlex.quote(line)} {shlex.quote(str(self.log))} || exit 1;; esac\ndone\n")
                hook.chmod(0o755)
                receive = self.origin / "hooks/pre-receive"
                _ = receive.write_text("#!/bin/sh\n"
                                       + f"grep -F {shlex.quote(line)} {shlex.quote(str(self.log))} || exit 1\n")
                receive.chmod(0o755)
                result = self.named_discard(*tips)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.repository_state().records, records)
                self.check_tips("", "")
                self.assertIn(line, self.log.read_text())
                self.assertEqual(self.command(self.repository, ["git", "config", "--get", "branch.old.remote"]).returncode, 1)
                retry = self.named_discard(*tips)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertIn("no local or origin branch", retry.stdout)
                restore = f"git push origin {remote}:{self.ref}"
                for tip in tips:
                    ref = f"refs/rescue/discarded/old/{tip[:12]}"
                    self.assertIn(ref, result.stdout)
                    self.assertEqual(self.git(self.repository, "rev-parse", ref), tip)
                self.assertIn(restore, result.stdout)
                _ = self.git(self.repository, *shlex.split(restore)[1:])
                self.check_tips("", remote)

    def test_named_discard_keeps_both_branches_when_rescue_fails(self) -> None:
        other = self.commit(self.repository, "later", "different work")
        ref = f"refs/rescue/discarded/old/{self.base[:12]}"
        _ = self.git(self.repository, "update-ref", ref, other)
        result = self.named_discard(self.base)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(ref, result.stderr)
        self.assertEqual(self.git(self.repository, "rev-parse", ref), other)
        self.check_tips(self.base, self.base)
        self.assertFalse(self.log.exists())

    def test_named_discard_keeps_both_branches_if_a_blob_is_missing(self) -> None:
        blob = self.git(self.repository, "rev-parse", "old:code.txt")
        (self.repository / ".git/objects" / blob[:2] / blob[2:]).unlink()
        result = self.named_discard(self.base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(blob, result.stderr)
        self.check_tips(self.base, self.base)
        self.assertFalse(self.log.exists())

    def test_named_discard_resumes_after_origin_deletion(self) -> None:
        lock = self.repository / ".git/refs/heads/old.lock"
        lock.touch()
        first = self.named_discard(self.base)
        self.assertEqual(first.returncode, 1, first.stderr)
        self.check_tips(self.base, "")
        self.assertIn(f"branch=old local={self.base} origin={self.base}", self.log.read_text())
        lock.unlink()
        retry = self.named_discard(self.base)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.check_tips("", "")

        self.setUp()
        remote = self.git(self.origin, "commit-tree", "main^{tree}", "-p", self.base, "-m", "Remote only")
        _ = self.git(self.origin, "update-ref", self.ref, remote)
        lock.touch()
        first = self.named_discard(self.base, remote)
        self.assertEqual(first.returncode, 1, first.stderr)
        self.check_tips(self.base, "")
        lock.unlink()
        retry = self.named_discard(self.base, remote)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.check_tips("", "")
        unrelated = self.commit(self.repository, "other", "another repository")
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.record_discard("old", unrelated, "")
        repeated = self.named_discard(self.base, remote)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        for tip in (self.base, remote):
            for result in (retry, repeated):
                self.assertIn(f"git push origin {tip}:{self.ref}", result.stdout)
        missing = self.named_discard(self.base, unrelated)
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn("no local or origin branch", missing.stderr)

        self.setUp()
        _ = self.git(self.repository, "config", "branch.old.remote", "origin")
        config = self.repository / ".git/config"
        hook = self.repository / ".git/hooks/reference-transaction"
        _ = hook.write_text(
            "#!/bin/sh\n"
            + 'if test "$1" = committed && grep -q " refs/heads/old$"; then\n'
            + f"    echo '[broken' >> {shlex.quote(str(config))}\nfi\n")
        hook.chmod(0o755)
        failed = self.named_discard(self.base)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("bad config", failed.stderr)
        _ = config.write_text(config.read_text().removesuffix("[broken\n"))
        self.check_tips("", "")
        self.assertEqual(self.git(self.repository, "config", "branch.old.remote"), "origin")
        retry = self.named_discard(self.base)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.command(self.repository, ["git", "config", "--get", "branch.old.remote"]).returncode, 1)

    def test_discard_logs_both_tips_before_origin_and_local_deletion(self) -> None:
        remote = self.commit(self.repository, "later", "remote work")
        _ = self.git(self.repository, "push", "origin", f"HEAD:{self.ref}")
        preview = self.preview_branch(origin=remote)
        hook = self.origin / "hooks/pre-receive"
        line = f" branch=old local={self.base} origin={remote}"
        _ = hook.write_text(
            "#!/bin/sh\n"
            + f"grep -F {shlex.quote(line)} {shlex.quote(str(self.log))} || exit 1\n"
            + "unset $(git rev-parse --local-env-vars)\n"
            + f"git -C {shlex.quote(str(self.repository))} show-ref --verify --quiet {self.ref}\n"
        )
        hook.chmod(0o755)
        result = self.delete_branch(preview)
        self.assertEqual(result.returncode, 0, result.stderr)
        entry, = self.log.read_text().splitlines()
        self.assertTrue(entry.endswith(line))
        self.check_tips("", "")
        for tip in (self.base, remote):
            ref = f"refs/rescue/discarded/old/{tip[:12]}"
            self.assertEqual(self.git(self.repository, "rev-parse", ref), tip)
            self.assertIn(f"{ref}: git push origin {tip}:{self.ref}\n", result.stdout)

    def test_branch_deletion_keeps_both_branches_when_a_tip_cannot_be_saved(self) -> None:
        other = self.commit(self.repository, "later", "different work")
        ref = f"refs/rescue/discarded/old/{self.base[:12]}"
        _ = self.git(self.repository, "update-ref", ref, other)
        gone = self.root / "gone"
        for path in ((), (gone,)):
            with self.subTest(path=path):
                result = self.delete_branch(self.preview_branch(*path), *path)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"{ref} does not hold {self.base}", result.stderr)
                self.check_tips(self.base, self.base)
                self.assertFalse(self.log.exists())

    def test_delete_origin_branch_saves_a_commit_that_main_does_not_contain(self) -> None:
        only_here = self.git(self.origin, "commit-tree", "main^{tree}", "-p", self.base, "-m", "Only on origin")
        blocked = f"refs/rescue/discarded/old/{only_here[:12]}"
        _ = self.git(self.origin, "update-ref", self.ref, only_here)
        command = [sys.executable, str(Path(worktrees.__file__).with_name("delete_origin_branch.py")),
                   str(self.repository), "origin", self.ref, only_here]

        def delete() -> subprocess.CompletedProcess[str]:
            return subprocess.run(command, env=self.environment, capture_output=True, text=True, check=False)

        _ = self.git(self.repository, "update-ref", blocked, self.base)
        refused = delete()
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn(f"{blocked} does not hold {only_here}", refused.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", self.ref), only_here)
        _ = self.git(self.repository, "update-ref", "-d", blocked)
        deleted = delete()
        self.assertEqual(deleted.returncode, 0, deleted.stdout + deleted.stderr)
        self.assertEqual(self.git(self.origin, "for-each-ref", self.ref), "")
        self.assertEqual(self.git(self.repository, "rev-parse", blocked), only_here)
        self.assertIn(f"{blocked}: git push origin {only_here}:{self.ref}", deleted.stdout)

    def test_discard_accepts_absent_origin_branch(self) -> None:
        _ = self.git(self.origin, "update-ref", "-d", self.ref, self.base)
        result = self.delete_branch(self.preview_branch(origin=""))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"branch=old local={self.base} origin=-", self.log.read_text())
        self.check_tips("", "")

    def test_discard_without_a_local_branch_requires_another_origin_holder(self) -> None:
        unique = self.git(self.origin, "commit-tree", "main^{tree}", "-p", self.base, "-m", "Only on origin")
        for case, refusal in (("missing", "no local or origin branch"), ("unique", "1 commit"),
                              ("shared", ""), ("merged", ""), ("ancestor", ""), ("symbolic", "1 commit"),
                              ("indirect", "protected origin default branch")):
            with self.subTest(case=case):
                ref = f"refs/heads/{case}"
                tip = self.base if case == "merged" else unique
                main_tip = self.base
                if case in ("ancestor", "symbolic"):
                    tip = self.git(self.origin, "commit-tree", "main^{tree}", "-p", self.base, "-m", case)
                if case == "ancestor":
                    main_tip = self.git(self.origin, "commit-tree", "main^{tree}", "-p", tip, "-m", "Later")
                    _ = self.git(self.origin, "update-ref", "refs/heads/main", main_tip)
                if case == "indirect":
                    _ = self.git(self.origin, "update-ref", "refs/heads/holder", tip)
                    _ = self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/peer")
                if case in ("symbolic", "indirect"):
                    _ = self.git(self.origin, "symbolic-ref", "refs/heads/peer", ref)
                if case != "missing":
                    _ = self.git(self.origin, "update-ref", ref, tip)
                if case == "shared":
                    _ = self.git(self.origin, "update-ref", "refs/heads/peer", tip)
                if case == "symbolic":
                    _ = self.git(self.repository, "config", "protocol.version", "0")
                result = self.run_branch("branch-only-preview", self.repository, ref, self.previews, "600")
                if refusal:
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(refusal, result.stdout)
                    if case == "indirect":
                        # Local Git reports the final target of HEAD. Some servers report each link.
                        for target, message in ((ref, refusal), ("refs/meta/alias", "default branch chain leaves refs/heads")):
                            with self.subTest(target=target):
                                output = (f"ref: refs/heads/peer\tHEAD\n{tip}\tHEAD\nref: {target}\trefs/heads/peer\n"
                                          f"{tip}\trefs/heads/peer\n{tip}\t{ref}\n{tip}\trefs/heads/holder\n")
                                with self.assertRaisesRegex(worktrees.Refused, message):
                                    _ = worktrees.parse_branch_origin(str(self.origin), ref, output, all_heads=True)
                        with self.subTest(case="Unicode separator"):
                            neighbor = "refs/heads/release\u2028candidate"
                            output = f"{tip}\t{ref}\n{self.base}\t{neighbor}\n"
                            origin = worktrees.parse_branch_origin(str(self.origin), ref, output, all_heads=True)
                            self.assertEqual(origin.heads, {ref: tip, neighbor: self.base})
                    if case == "unique":
                        _ = self.git(self.origin, "update-ref", "-d", ref, tip)
                    continue
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                fields = cast(dict[str, object], json.loads(result.stdout))
                self.assertEqual(fields["origin_commit"], tip)
                holder = "peer" if case == "shared" else "main"
                self.assertEqual(fields["held_by"], {"branch": holder, "tip": tip if holder == "peer" else main_tip})
                previews = {ref: cast(str, fields["preview_id"])}
                if case == "shared":
                    peer = self.run_branch("branch-only-preview", self.repository, "refs/heads/peer", self.previews, "600")
                    self.assertEqual(peer.returncode, 0, peer.stdout)
                    peer_fields = cast(dict[str, object], json.loads(peer.stdout))
                    previews["refs/heads/peer"] = cast(str, peer_fields["preview_id"])
                for branch, preview in previews.items():
                    confirmed = self.run_branch("confirm-deletion", self.previews, preview)
                    self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
                for branch, preview in previews.items():
                    removed = self.run_branch("delete-branch-only", self.previews, preview, self.repository, branch)
                    remaining = self.git(self.origin, "for-each-ref", "--format=%(objectname)", branch)
                    if branch == ref:
                        self.assertEqual(removed.returncode, 0, removed.stderr)
                        self.assertEqual(remaining, "")
                        self.assertIn(f"branch={case} local=- origin={tip}", self.log.read_text())
                    else:
                        self.assertEqual(removed.returncode, 1)
                        self.assertIn("1 commit", removed.stderr)
                        self.assertEqual(remaining, tip)

    def test_discard_refuses_changed_local_tip(self) -> None:
        preview = self.preview_branch()
        new = self.commit(self.repository, "later", "new")
        _ = self.git(self.repository, "update-ref", self.ref, new)
        self.assertEqual(self.delete_branch(preview).returncode, 1)
        self.check_tips(new, self.base)
        self.assertFalse(self.log.exists())

    def test_discard_refuses_changed_origin_tip(self) -> None:
        preview = self.preview_branch()
        new = self.commit(self.repository, "later", "new")
        _ = self.git(self.repository, "push", "origin", f"HEAD:{self.ref}")
        self.assertEqual(self.delete_branch(preview).returncode, 1)
        self.check_tips(self.base, new)
        self.assertFalse(self.log.exists())

    def test_discard_refuses_main_checked_out_and_origin_default_branches(self) -> None:
        _ = self.git(self.origin, "symbolic-ref", "HEAD", self.ref)
        for branch, reason in (("main", "protected branch"), ("integration", "registered worktree"),
                               ("old", "protected origin default branch")):
            with self.subTest(branch=branch):
                result = self.run_branch("branch-only-preview", self.repository, f"refs/heads/{branch}",
                                         self.previews, "600")
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stdout)
        self.check_tips(self.base, self.base)

    def test_discard_refuses_record_after_preview(self) -> None:
        preview = self.preview_branch()
        folder = self.root / "recorded"
        folder.mkdir()
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(worktrees.new_record(folder, "old", self.repository,
                                                        self.base, "fixture-unit", "main"))
        result = self.delete_branch(preview)
        self.assertEqual(result.returncode, 1)
        self.assertIn("worktree record", result.stderr)
        self.check_tips(self.base, self.base)

    def test_origin_failure_keeps_local_branch(self) -> None:
        preview = self.preview_branch()
        _ = self.git(self.origin, "config", "receive.denyDeletes", "true")
        result = self.delete_branch(preview)
        self.assertEqual(result.returncode, 1)
        self.assertIn("delete failed", result.stderr)
        self.check_tips(self.base, self.base)

    def test_branch_only_with_path_keeps_origin(self) -> None:
        gone = self.root / "gone"
        result = self.delete_branch(self.preview_branch(gone), gone)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_tips("", self.base)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    _ = unittest.main()
