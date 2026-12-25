"""Test numbered records in a private state folder."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.agents.remote import local_machine
from scripts.lib import conf, showrunner_state, testing_marker
from scripts.lib.garbage_test_support import loop_objects
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import issues, production_names, record_store, staff, the_list
from scripts.production.issues import Issue


class NumberedRecordsTests(unittest.TestCase):
    def list_directory(self, keeper: staff.StaffId) -> Path:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        configuration = directory / "config"
        configuration.mkdir()
        _ = (configuration / "console.conf").write_text(f"page.list.owner={keeper}\n")
        self.enterContext(patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(directory), "CONF_DIR": str(configuration)}))
        return directory

    def test_an_unavailable_list_keeper_names_the_key_the_id_the_cause_and_a_command(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        _ = self.list_directory(keeper)
        settings = conf.read("console")
        producer = staff.StaffRow(keeper, "producer", "keeper", staff.StaffRoot(), current_session=keeper)
        exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
        cases = ((staff.StaffSnapshot(()), "no staff row has this ID"),
                 (staff.StaffSnapshot((replace(producer, kind="showrunner"),)), "the row is a showrunner, not a producer"),
                 (staff.StaffSnapshot((producer,), pending_retire=(keeper,)), "the row waits for retirement"),
                 (staff.StaffSnapshot((replace(producer, exited=exited),)), "the row has an exit record"),
                 (staff.StaffSnapshot((replace(producer, doc=staff.WrappedDoc("natedev", Path("/fixture/doc.md"))),)),
                  "the row has a wrapped document"),
                 (staff.StaffSnapshot((replace(producer, worktree=staff.RemovedWorktree("natedev", Path("/fixture/tree"))),)),
                  "the row has a removed worktree"))
        for members, cause in cases:
            with self.subTest(cause=cause):
                self.assertIsNone(record_store.list_keeper(settings, members))
                with self.assertRaises(ValueError) as raised:
                    _ = record_store.list_keeper_row(settings, members)
                self.assertEqual(str(raised.exception), f"The List producer is unavailable: page.list.owner is {keeper}, and {cause}. "
                                 + f"Check the row with: {staff.row_check(keeper)}")
        self.assertEqual(record_store.list_keeper_row(settings, staff.StaffSnapshot((producer,))), producer)

    def test_the_key_reader_refuses_an_empty_value_or_a_value_that_is_not_a_staff_id(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        _ = self.list_directory(keeper)
        check = "Check it with: ~/.claude/scripts/lib/py ~/.claude/scripts/lib/conf.py get console page.list.owner"
        for value, cause in (("", "page.list.owner='': value is empty"), ("morty", "'morty' is not a staff ID"),
                             ("01a00000-0000", "'01a00000-0000' is not a staff ID")):
            _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "console.conf", f"page.list.owner={value}\n")
            with self.subTest(value=value), self.assertRaises(staff.ListKeeperUnset) as raised:
                _ = staff.list_keeper_id()
            text = str(raised.exception)
            self.assertTrue(text.startswith("page.list.owner in config/console.conf gives no List producer staff ID: "), text)
            self.assertTrue(text.endswith(f"{cause}. {check}"), text)
            with self.assertRaisesRegex(ValueError, "^The List producer is unavailable: page.list.owner in config/console.conf"):
                _ = record_store.list_keeper_row(conf.read("console"), staff.StaffSnapshot(()))

    def test_the_list_producer_row_counts_a_row_with_an_exit_record(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        _ = self.list_directory(keeper)
        row = staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper,
                             exited=staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request"))
        members = staff.StaffSnapshot((row,))
        self.assertEqual(the_list.list_producer_row(members), row)
        self.assertEqual(the_list.list_sender_name(members), "morty")
        self.assertIsNone(record_store.list_keeper(conf.read("console"), members))

    def test_the_sender_label_without_a_list_producer_writes_one_anomaly_line(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        _ = self.list_directory(keeper)
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(the_list.list_sender_name(staff.StaffSnapshot(())), "the List producer")
        self.assertEqual(errors.getvalue(), 'anomaly: the sender label is "the List producer": No current producer row has '
                         + f"the List producer ID {keeper} from page.list.owner. Check the row with: {staff.row_check(keeper)}\n")

    def test_list_sequence_starts_from_records_and_the_migration_log(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        directory = self.list_directory(keeper)
        store = record_store.NumberedRecords(keeper, "list", "L", "list item", ValueError)
        morty = staff.StaffRow(store.owner, "producer", "morty", staff.StaffRoot(), current_session=store.owner)
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((morty,))))
        former = directory / "former-keeper" / "list"
        former.mkdir(parents=True)
        closed = former / "L207.md"
        _ = closed.write_text('state: "Closed"\n\n## Log\n\nRemoved from the List.\n')
        history = store.folder() / ".migration-complete.json"
        with store.locked():
            self.assertEqual(store.next_number(), 208)
            _ = history.write_text(json.dumps({"records": {"L208.md": "fixture hash"}}))
            self.assertEqual(store.next_number(), 209)
            with self.assertRaisesRegex(ValueError, "below the saved sequence"):
                store.reserve_number(208)
            store.reserve_number(209)
            history.unlink()
            closed.unlink()
            self.assertEqual(store.next_number(), 210)
            with self.assertRaisesRegex(ValueError, "below the saved sequence"):
                store.reserve_number(208)
            self.assertEqual(store.next_number(), 210)
            _ = store.counter_path().write_text("invalid\n")
            with self.assertRaisesRegex(ValueError, "invalid next number"):
                _ = store.next_number()

    def test_second_keeper_cannot_allocate_a_list_number(self) -> None:
        keeper = staff.StaffId("01a00000-0000-7000-8000-000000000001")
        _ = self.list_directory(keeper)
        second = staff.StaffId("01a00000-0000-7000-8000-000000000002")
        members = staff.StaffSnapshot((
            staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper),
            staff.StaffRow(second, "producer", "second", staff.StaffRoot(), current_session=second),
        ))
        self.enterContext(staff.supplied_snapshot(members))
        store = record_store.NumberedRecords(second, "list", "L", "list item", ValueError)
        with self.assertRaisesRegex(ValueError, "only morty's List folder"):
            _ = store.next_number()
        with self.assertRaisesRegex(ValueError, "only morty's List folder"):
            store.reserve_number(1)
        self.assertFalse(store.folder().exists())

    def git_history_fixture(self) -> Path:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = directory / "config"
        _ = write_config_fixture(settings / "production.conf", "record_store.history_cache_entries=128\n")
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                                 "CONF_DIR": str(settings), "SHOWRUNNER_STATE_DIR": str(directory / "state")}))
        _ = self.git(directory, "init", "-b", "main")
        return directory / "production.md"

    def logs_read(self, doc: Path, expected: set[Path], *, new_process: bool = False) -> int:
        """Read the folders again and count the full log reads. A new process has no history in memory."""
        if new_process:
            record_store._history_cache.clear()  # pyright: ignore[reportPrivateUsage]
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            found = set(record_store.historical_issue_folders(doc, sources=record_store.DerivedSources()))
        self.assertEqual(found, expected)
        return sum("--follow" in str(call) for call in git.call_args_list)

    def saved_histories(self) -> list[Path]:
        return list((Path(os.environ["SHOWRUNNER_STATE_DIR"]) / "counts/folder-history").glob("*"))

    def git(self, directory: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(directory), "-c", "user.name=Fixture",
                               "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *arguments],
                              capture_output=True, check=True, text=True).stdout.strip()

    def commit_folder(self, doc: Path, folder: Path) -> str:
        _ = doc.write_text(f"- **Proposals:** {folder}\n")
        _ = self.git(doc.parent, "add", doc.name)
        _ = self.git(doc.parent, "commit", "-m", "Set the proposals folder.")
        return self.git(doc.parent, "rev-parse", "HEAD")

    def commit_other_file(self, root: Path) -> None:
        _ = (root / "other.md").write_text("Another file.\n")
        _ = self.git(root, "add", "other.md")
        _ = self.git(root, "commit", "-m", "Change another file.")

    def test_history_reuses_one_log_until_a_commit_changes(self) -> None:
        doc = self.git_history_fixture()
        old, new = (doc.parent / name for name in ("old", "new"))
        _ = self.commit_folder(doc, old)
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (old,))
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (old,))
            self.assertEqual(git.call_count, 2)  # One tip read and one log read.
        _ = self.commit_folder(doc, new)
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {old, new})

    def test_history_tracks_git_sources_without_a_usable_cache_limit(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        _ = self.commit_folder(doc, folder)
        settings = Path(os.environ["CONF_DIR"]) / "production.conf"

        _ = write_config_fixture(settings, "record_store.history_cache_entries=0\n")
        uncached_sources: list[Path] = []
        self.assertEqual(tuple(record_store.historical_issue_folders(doc, sources=uncached_sources)), (folder,))

        _ = write_config_fixture(settings, "record_store.history_cache_entries=128\n")
        cached_sources: list[Path] = []
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            self.assertEqual(tuple(record_store.historical_issue_folders(doc, sources=cached_sources)), (folder,))
            self.assertEqual(git.call_count, 2)  # One tip read and one log read.
        self.assertIn(doc.parent / ".git/refs/heads/main", cached_sources)
        self.assertCountEqual(uncached_sources, cached_sources)

    def test_history_inputs_leave_no_reference_loop(self) -> None:
        doc = self.git_history_fixture()
        _ = self.commit_folder(doc, doc.parent / "proposals")
        settings = Path(os.environ["CONF_DIR"]) / "production.conf"
        _ = write_config_fixture(settings, "record_store.history_cache_entries=0\n")
        self.assertTrue(tuple(record_store.historical_issue_folders(doc)))
        self.assertEqual(loop_objects(lambda: tuple(record_store.historical_issue_folders(doc))), 0)

    def test_history_follows_branches_and_detached_worktree_heads(self) -> None:
        doc = self.git_history_fixture()
        current, former = (doc.parent / name for name in ("current", "former"))
        first = self.commit_folder(doc, current)
        linked = doc.parent / "linked"
        _ = self.git(doc.parent, "worktree", "add", "--detach", str(linked))
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current})
        alternate = self.commit_folder(linked / doc.name, former)
        alias = doc.parent / "old-linked"
        alias.symlink_to(linked, target_is_directory=True)
        self.assertEqual(set(record_store.historical_issue_folders(alias / doc.name)), {current, former})
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current, former})
        _ = self.git(linked, "switch", "--detach", first)
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current})

        _ = self.git(doc.parent, "branch", "review/former", alternate)
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current, former})
        _ = self.git(doc.parent, "pack-refs", "--all")
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current, former})
        _ = self.git(doc.parent, "branch", "-D", "review/former")
        self.assertEqual(set(record_store.historical_issue_folders(doc)), {current})

    def test_history_tracks_included_git_config(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        _ = self.commit_folder(doc, folder)
        included = doc.parent / "work settings"
        _ = included.write_text("[diff]\n\trenameLimit = 20\n")
        _ = self.git(doc.parent, "config", "include.path", str(included))
        sources: list[Path] = []
        self.assertEqual(tuple(record_store.historical_issue_folders(doc, sources=sources)), (folder,))
        self.assertIn(included, sources)
        _ = included.write_text("[diff]\n\trenameLimit = 30\n")
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
            self.assertEqual(git.call_count, 2)  # One tip read and one log read.

    def test_a_moved_ref_reads_the_log_only_for_a_document_change(self) -> None:
        doc = self.git_history_fixture()
        root = doc.parent
        folder, new = root / "proposals", root / "new"
        first = self.commit_folder(doc, folder)
        self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))

        _ = self.git(root, "branch", "review")
        self.assertEqual(self.logs_read(doc, {folder}), 0)
        self.commit_other_file(root)
        self.assertEqual(self.logs_read(doc, {folder}), 0)
        _ = self.git(root, "reset", "--hard", first)
        self.assertEqual(self.logs_read(doc, {folder}), 0)
        _ = self.git(root, "pack-refs", "--all")
        self.assertEqual(self.logs_read(doc, {folder}), 0)
        _ = self.commit_folder(doc, new)
        self.assertEqual(self.logs_read(doc, {folder, new}), 1)
        _ = self.git(root, "reset", "--hard", first)
        self.assertEqual(self.logs_read(doc, {folder}), 1)

    def test_a_new_process_reads_the_log_only_for_a_document_change(self) -> None:
        doc = self.git_history_fixture()
        root = doc.parent
        folder, new = root / "proposals", root / "new"
        _ = self.commit_folder(doc, folder)
        self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        with patch.object(record_store, "write_text_atomic", side_effect=AssertionError("Git read no log.")):
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 0)
            self.commit_other_file(root)
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 0)
            _ = self.git(root, "worktree", "add", "--detach", str(root / "linked"))
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 0)
            _ = self.git(root, "worktree", "remove", str(root / "linked"))
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 0)
        _ = self.git(root, "switch", "-c", "side")
        _ = self.commit_folder(doc, new)
        _ = self.git(root, "switch", "main")
        self.assertEqual(self.logs_read(doc, {folder, new}, new_process=True), 1)

    def test_a_merged_branch_that_changes_the_folder_back_is_read(self) -> None:
        for new_process in (False, True):
            with self.subTest(new_process=new_process):
                doc = self.git_history_fixture()
                root = doc.parent
                folder, former = root / "proposals", root / "former"
                _ = self.commit_folder(doc, folder)
                self.assertEqual(self.logs_read(doc, {folder}), 1)
                _ = self.git(root, "switch", "-c", "side")
                _ = self.commit_folder(doc, former)
                _ = self.commit_folder(doc, folder)
                _ = self.git(root, "switch", "main")
                self.commit_other_file(root)  # Git then ignores the side branch, unless it reads the full history.
                _ = self.git(root, "merge", "--no-ff", "-m", "Merge the side branch.", "side")
                # "git branch -D" also writes the Git configuration, which alone causes a log.
                _ = self.git(root, "update-ref", "-d", "refs/heads/side")
                self.assertEqual(self.logs_read(doc, {folder, former}, new_process=new_process), 1)

    def test_a_merge_of_main_into_an_older_branch_needs_no_log(self) -> None:
        for new_process in (False, True):
            with self.subTest(new_process=new_process):
                doc = self.git_history_fixture()
                root = doc.parent
                folder, new = root / "proposals", root / "new"
                _ = self.commit_folder(doc, folder)
                _ = self.git(root, "switch", "-c", "older")
                self.commit_other_file(root)
                _ = self.git(root, "switch", "main")
                _ = self.commit_folder(doc, new)
                self.assertEqual(self.logs_read(doc, {folder, new}), 1)
                _ = self.git(root, "switch", "older")
                _ = self.git(root, "merge", "--no-ff", "-m", "Merge main.", "main")
                self.assertEqual(self.logs_read(doc, {folder, new}, new_process=new_process), 0)

    def test_a_replaced_commit_is_read(self) -> None:
        doc = self.git_history_fixture()
        root = doc.parent
        folder, new = root / "proposals", root / "new"
        first = self.commit_folder(doc, folder)
        _ = self.git(root, "switch", "-c", "side")
        other = self.commit_folder(doc, new)
        _ = self.git(root, "switch", "main")
        refs = ("refs/heads/main",)

        def folders() -> set[Path]:
            return set(record_store.historical_issue_folders(doc, history_scope=refs))

        self.assertEqual(folders(), {folder})
        tree = self.git(root, "rev-parse", f"{other}^{{tree}}")
        _ = self.git(root, "replace", first, self.git(root, "commit-tree", tree, "-m", "Replace the first commit."))
        self.assertEqual(folders(), {new})

    def test_only_another_git_program_makes_a_new_history(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        _ = self.commit_folder(doc, folder)
        self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        programs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = f"{programs}{os.pathsep}{os.environ['PATH']}"
        with patch.dict(os.environ, {"PATH": path, "GIT_EDITOR": "another-editor"}):
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 0)
            self.assertEqual(len(self.saved_histories()), 1)
            git = shutil.which("git")
            assert git is not None
            other = programs / "git"
            _ = other.write_text(f'#!/bin/sh\nexec {shlex.quote(git)} "$@"\n')
            other.chmod(0o755)
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        self.assertEqual(len(self.saved_histories()), 2)

    def test_an_unusable_saved_history_asks_git(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        _ = self.commit_folder(doc, folder)
        self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        saved, = self.saved_histories()
        good = cast(dict[str, object], json.loads(saved.read_text()))
        for name, text in (("damaged", "{"), ("another form", "[]"), ("old version", json.dumps({**good, "version": 0})),
                           ("folders in another type", json.dumps({**good, "folders": str(folder)})),
                           ("relative folder", json.dumps({**good, "folders": ["proposals"]})),
                           ("no ref tips", json.dumps({**good, "tips": []})),
                           ("unknown ref tips", json.dumps({**good, "tips": ["1" * 40]}))):
            with self.subTest(name):
                _ = saved.write_text(text)
                self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
                self.assertEqual(json.loads(saved.read_text()), good)
        with self.subTest("missing"):
            saved.unlink()
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        with self.subTest("other environment"), patch.dict(os.environ, {"GIT_DIFF_OPTS": "--unified=1"}):
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        with self.subTest("other Git settings"):
            _ = self.git(doc.parent, "config", "diff.renameLimit", "20")
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)
        with self.subTest("failed write"), patch.object(record_store, "write_text_atomic", side_effect=OSError("full")):
            saved.unlink()
            self.assertEqual(self.logs_read(doc, {folder}, new_process=True), 1)

    def test_the_saved_histories_stay_at_the_limit(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        settings = Path(os.environ["CONF_DIR"]) / "production.conf"
        docs = [doc.with_name(f"{name}.md") for name in ("first", "second", "third")]
        for path in docs:
            _ = self.commit_folder(path, folder)
        _ = write_config_fixture(settings, "record_store.history_cache_entries=0\n")
        self.assertEqual(self.logs_read(docs[0], {folder}), 1)
        self.assertEqual(self.saved_histories(), [])
        _ = write_config_fixture(settings, "record_store.history_cache_entries=2\n")
        for age, path in enumerate(docs):
            known = set(self.saved_histories())
            self.assertEqual(self.logs_read(path, {folder}), 1)
            added, = set(self.saved_histories()) - known
            os.utime(added, (age, age))
        self.assertEqual(len(self.saved_histories()), 2)
        self.assertEqual([self.logs_read(path, {folder}, new_process=True) for path in reversed(docs)], [0, 0, 1])

    def test_a_backup_is_read_again_only_after_a_commit_that_changes_the_document(self) -> None:
        backup = self.git_history_fixture().parent
        saved = backup / production_names.BACKUP_DOCUMENT_DIRECTORY / "production.md"
        saved.parent.mkdir()
        doc = backup.parent / "owner" / saved.name
        old, new = backup / "old", backup / "new"
        _ = self.commit_folder(saved, old)
        _ = self.enterContext(patch.object(record_store, "production_backup_checkout", return_value=backup))
        owner = staff.StaffId("01a00000-0000-7000-8000-000000000001")

        def logs_read(expected: set[Path]) -> tuple[int, int]:
            """Read the folders and count the Git commands and the full log reads."""
            with patch.object(subprocess, "run", wraps=subprocess.run) as git:
                found = record_store._backup_issue_folders(  # pyright: ignore[reportPrivateUsage]
                    owner, doc, record_store.DerivedSources(), review_scan=False,
                    history_scope=record_store.HistoryScope.ALL)
            self.assertEqual(set(found), expected)
            return git.call_count, sum("--follow" in str(call) for call in git.call_args_list)

        self.assertEqual(logs_read({old})[1], 1)
        self.assertEqual(logs_read({old}), (0, 0), "a backup with no change needs no Git command")
        self.commit_other_file(backup)
        self.assertEqual(logs_read({old})[1], 0)
        _ = self.commit_folder(saved, new)
        self.assertEqual(logs_read({old, new})[1], 1)
        record_store._history_cache.clear()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(logs_read({old, new})[1], 0, "a new process uses the saved history")

    def test_live_history_ignores_a_checkpoint_move(self) -> None:
        home = self.git_history_fixture().parent
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}))
        root = home / ".claude"
        doc = root / "docs/plans/sample-production.md"
        doc.parent.mkdir(parents=True)
        _ = self.git(root, "init", "-b", "main")
        published, pending, ignored = (home / name for name in ("published", "pending", "ignored"))
        first = self.commit_folder(doc, published)
        merge = home / "integration"
        _ = self.git(root, "worktree", "add", "-b", "integration", str(merge))
        _ = self.commit_folder(merge / doc.relative_to(root), pending)
        _ = self.git(root, "switch", "-c", "scratch")
        other = self.commit_folder(doc, ignored)
        _ = self.git(root, "switch", "main")
        _ = self.git(root, "branch", "-D", "scratch")
        live = doc.with_name("sample-production-live.md")
        _ = live.write_text(f"- **Merge checkout:** `{merge}`\n")
        checkpoint = root / ".git/refs/checkpoint-groups/sample"
        checkpoint.parent.mkdir()
        _ = checkpoint.write_text(first + "\n")
        sources = record_store.DerivedSources()
        self.assertEqual(set(record_store.historical_issue_folders(live, sources=sources)), {published, pending})
        self.assertNotIn(checkpoint, sources)
        # Repack the same tips to force a tip read.
        _ = self.git(root, "pack-refs", "--all")
        _ = checkpoint.write_text(other + "\n")
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            self.assertEqual(set(record_store.historical_issue_folders(live)), {published, pending})
        commands = [str(call) for call in git.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertIn("refs/heads/main", commands[0])
        self.assertIn("refs/heads/integration", commands[0])

    def test_history_retries_a_failed_git_read(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        _ = self.commit_folder(doc, folder)
        failed = subprocess.CompletedProcess(["git"], 1, stdout="", stderr="Git could not read a ref.")
        with patch.object(subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(OSError, "Git could not read a ref"):
                _ = tuple(record_store.historical_issue_folders(doc))
        with patch.object(subprocess, "run", side_effect=OSError("Git could not start.")):
            with self.assertRaisesRegex(OSError, "Git could not start"):
                _ = tuple(record_store.historical_issue_folders(doc))
        with patch.object(subprocess, "run", wraps=subprocess.run) as git:
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
            self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
            self.assertEqual(git.call_count, 2)  # One tip read and one log read.

    def test_history_skips_refs_to_missing_objects(self) -> None:
        doc = self.git_history_fixture()
        folder = doc.parent / "proposals"
        commit = self.commit_folder(doc, folder)
        # A Git cleanup can leave a ref whose object is gone for a moment.
        for name in ("aws-unit-gone", "aws-unit-also-gone"):
            _ = (doc.parent / ".git/refs/heads" / name).write_text("1" * 40 + "\n")
        self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
        _ = (doc.parent / ".git/refs/heads/aws-unit-good").write_text(commit + "\n")
        self.assertEqual(tuple(record_store.historical_issue_folders(doc)), (folder,))
        # Another Git fault names the repository and is not a fault of the document.
        failed = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: bad object HEAD")
        with patch.object(subprocess, "run", return_value=failed), \
                self.assertRaises(record_store.GitHistoryUnreadable) as raised:
            _ = tuple(record_store.historical_issue_folders(doc.parent / "other.md"))
        self.assertEqual((raised.exception.repository, raised.exception.detail),
                         (doc.parent, "fatal: bad object HEAD"))

    def test_private_state_keeps_the_proof_move_inside_its_folder_without_a_runner(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = root / "state"
        outside = root / "vault"
        private = state / "rust" / "hanadocs"
        for folder in (outside, private):
            folder.mkdir(parents=True)
            _ = (folder / "question.md").write_text("original")
        link = state / "alias"
        link.symlink_to(outside)
        config = root / "config"
        _ = write_config_fixture(config / "staff.conf", f"producer_folder_root={link}\n")
        _ = write_config_fixture(config / "issue_score.conf")
        owner = staff.StaffId("owner")
        registry = state / "review-folders" / owner / "question.json"
        registry.parent.mkdir(parents=True)
        _ = registry.write_text(json.dumps([str(outside)]))
        document = state / "production.md"
        _ = document.write_text(f"- **Proposals:** `{outside}`\n")
        with (patch.object(showrunner_state, "active_test_run_folder", return_value=None),
              patch.dict(os.environ, HOME=str(state), SHOWRUNNER_STATE_DIR=str(state), CONF_DIR=str(config),
                         STAFF_FILE=str(state / "staff.json"))):
            self.assertEqual(record_store.configured_review_vaults(), (private,))
            self.assertIsNone(record_store.issues_folder(document))
            self.assertEqual(record_store.known_folders(record_store.RecordKind.QUESTION, owner, (link,),
                                                        document=document, include_history=False),
                             (state / owner / "questions",))
            self.assertEqual(list(record_store.local_review_paths((outside,))), [private / "question.md"])

    def test_run_folder_supplies_the_question_store_after_the_environment_clears(self) -> None:
        run = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with testing_marker.mark_test_run_folder(run), patch.dict(os.environ, clear=True):
            self.assertEqual(record_store.default_question_folder(staff.StaffId("owner")),
                             run / "showrunner-state" / "owner" / "questions")

    def test_producer_question_folders_do_not_read_the_producer_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": directory}):
            root = Path(directory)
            owner = staff.StaffId("producer")
            document = root / "producer"
            document.mkdir()
            producer = staff.StaffRow(owner, "producer", "producer", staff.StaffRoot(),
                                      current_session=staff.StaffId(""), doc=staff.LiveDoc(local_machine(), document))
            members = staff.StaffSnapshot((producer,))
            registered = root / "former-questions"
            registered.mkdir()
            registry = root / "review-folders" / owner / "question.json"
            registry.parent.mkdir(parents=True)
            _ = registry.write_text(json.dumps([str(registered)]))

            self.assertCountEqual(
                record_store.staff_store_folders(record_store.RecordKind.QUESTION, members=members),
                [registered, root / owner / "questions"],
            )

    def test_f099_allocation_refuses_a_missing_named_production_document(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(root / "state")}))
        owner = staff.StaffId("fixture")
        document = root / "checkout" / "production.md"
        folder = root / "legacy-proposals"
        folder.mkdir()
        legacy = folder / "legacy.md"
        _ = legacy.write_text("P8")
        row = staff.StaffRow(owner, "showrunner", "fixture", staff.StaffRoot(), current_session=owner,
                             doc=staff.LiveDoc(local_machine(), document))
        _ = self.enterContext(patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))))
        sequence = root / "state" / "record-ids" / "proposal.water"
        with record_store.record_numbers(record_store.RecordKind.PROPOSAL, Path.read_text) as numbers:
            with self.assertRaisesRegex(record_store.RecordAllocationRefused, "production.md"):
                _ = numbers.next_id()
            self.assertFalse(sequence.exists())
            self.assertEqual(legacy.read_text(), "P8")

            document.parent.mkdir()
            _ = document.write_text(f"- **Proposals:** {folder}\n")
            self.assertEqual(numbers.next_id(), "P9")

    def test_unicode_separators_stay_inside_a_header_field(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": directory}):
            store = record_store.NumberedRecords(staff.StaffId("fixture"), "records", "R", "record", ValueError)
            text = "First\u2028Second\u2029Third"
            fields = {"id": "R1", "description": text, "state": "open"}
            body = "Body text\n"
            with store.locked():
                store.write("R1", fields, body)

            self.assertIn(text.encode("utf-8"), store.path("R1").read_bytes())
            self.assertEqual(store.read("R1"), record_store.RecordText(fields, body))
            self.assertEqual(store.field("R1", "description"), text)

    def test_shared_record_folders_read_the_state_root_and_each_link_once(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first, second = root / "first", root / "second"
        (first / "keeper" / "list").mkdir(parents=True)
        (first / "alias").symlink_to(first / "keeper")
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(first)}))
        keeper = record_store.NumberedRecords(staff.StaffId("keeper"), "list", "L", "list item", ValueError)
        alias = record_store.NumberedRecords(staff.StaffId("alias"), "list", "L", "list item", ValueError)
        invalid = record_store.NumberedRecords(staff.StaffId(".."), "list", "L", "list item", ValueError)
        expected = (keeper.folder(), alias.folder(), record_store.folder_identity(alias.folder()))
        self.assertEqual(expected[2], (first / "keeper" / "list").resolve())
        with record_store.shared_record_folders():
            os.environ["SHOWRUNNER_STATE_DIR"] = str(second)
            self.assertEqual((keeper.folder(), alias.folder(), record_store.folder_identity(alias.folder())), expected)
            with patch.object(Path, "resolve", side_effect=AssertionError("resolve")):
                self.assertEqual(record_store.folder_identity(alias.folder()), expected[2])
            with self.assertRaisesRegex(ValueError, "invalid owner staff id"):
                _ = invalid.folder()
        self.assertEqual(keeper.folder(), second / "keeper" / "list")
        self.assertEqual(record_store.folder_identity(alias.folder()), (second / "alias" / "list").resolve())

    def test_shared_record_headers_match_uncached_reads_until_a_file_changes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(root / "state")}))
        archive = root / "archive"
        archive.mkdir()
        record = root / "P1.md"
        _ = record.write_text("---\nstatus: open\ntags:\n  - a\n  - b\nstatus: closed\nowner: x\n---\nBody\n")
        filed = archive / "P2.md"
        _ = filed.write_text("---\nstatus: open\nowner: y\n---\n")
        unclosed = root / "P3.md"
        _ = unclosed.write_text("---\nstatus: open\n")
        missing = root / "P4.md"
        keys = frozenset({"status", "tags"})

        def closed(issue: Issue) -> bool:
            return issue.value("status") == "closed"

        def reads() -> list[object]:
            results: list[object] = []
            for path in (record, filed, unclosed, missing):
                for read in (lambda: record_store.read_header(path),
                             lambda: record_store.read_header(path, keys=keys),
                             lambda: record_store.read_header(path, keys=keys, select=closed),
                             lambda: record_store.read_header(path, strict=True),
                             lambda: record_store.read_header(path, strict=True, keys=keys, select=closed),
                             lambda: record_store.read_header(path, sources=[]),
                             lambda: record_store.read_header(path, sources=[], keys=keys)):
                    try:
                        results.append(read())
                    except (OSError, ValueError) as error:
                        results.append(type(error))
            return results

        expected = reads()
        with record_store.shared_record_headers():
            self.assertEqual(reads(), expected)
            self.assertEqual(reads(), expected)
            record_store.read_header(record)["status"].append("changed")
            self.assertEqual(reads(), expected)
        saved = root / "state" / "counts" / "record-headers.json"
        entries = cast(dict[str, dict[str, object]], json.loads(saved.read_text()))["entries"]
        self.assertEqual(len(entries), 3)
        with patch.object(issues, "read_issue_header", side_effect=AssertionError("read")), \
                patch.object(issues, "issue_text_header", side_effect=AssertionError("read")), \
                record_store.shared_record_headers():
            self.assertEqual(record_store.read_header(record, keys=keys), {"status": ["closed"], "tags": ["a", "b"]})
            self.assertEqual(record_store.read_header(filed, strict=True), {"status": ["open"], "owner": ["y"]})
        _ = record.write_text("---\nstatus: open\nowner: z\n---\n")
        with record_store.shared_record_headers():
            self.assertEqual(record_store.read_header(record), {"status": ["open"], "owner": ["z"]})


class SourceChecksTests(unittest.TestCase):
    def folder(self) -> Path:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (folder / "record.md").write_text("first\n")
        return folder

    @staticmethod
    def checks(folder: Path) -> tuple[record_store.SourceChecks, dict[Path, record_store.FileStamp]]:
        sources = record_store.DerivedSources()
        stamp = record_store.file_stamp(folder)
        sources.note_folder(folder, stamp)
        return sources.checks(), {folder: stamp}

    @staticmethod
    def moved(stamps: dict[Path, record_store.FileStamp]) -> dict[Path, record_store.FileStamp]:
        return {path: now for path, stamp in stamps.items() if (now := record_store.file_stamp(path)) != stamp}

    def test_a_folder_with_the_same_entries_reads_the_same(self) -> None:
        folder = self.folder()
        checks, stamps = self.checks(folder)
        temporary = folder / "record.md.tmp"
        _ = temporary.write_text("draft\n")
        temporary.unlink()
        moved = self.moved(stamps)
        self.assertEqual(moved.keys(), {folder})
        self.assertTrue(checks.same_read(moved))

    def test_a_new_or_replaced_entry_needs_a_full_read(self) -> None:
        for change in ("new", "replaced"):
            with self.subTest(change=change):
                folder = self.folder()
                checks, stamps = self.checks(folder)
                if change == "new":
                    _ = (folder / "second.md").write_text("second\n")
                else:
                    replacement = folder / "record.md.tmp"
                    _ = replacement.write_text("changed\n")
                    _ = replacement.replace(folder / "record.md")
                self.assertFalse(checks.same_read(self.moved(stamps)))

    def test_a_derived_result_decides_for_its_paths(self) -> None:
        folder = self.folder()
        ref = folder / "HEAD"
        _ = ref.write_text("one\n")
        for expected in (True, False):
            sources = record_store.DerivedSources()
            sources.derive([ref], lambda _moved, result=expected: result)
            self.assertEqual(sources.checks().same_read({ref: record_store.MISSING_STAMP}), expected)

        def fail(_moved: frozenset[Path]) -> bool:
            raise OSError("Git cannot read the refs.")
        sources = record_store.DerivedSources()
        sources.derive([ref], fail)
        self.assertFalse(sources.checks().same_read({ref: record_store.MISSING_STAMP}))
        # A moved path that no check covers always needs a full read.
        sources = record_store.DerivedSources()
        sources.derive([ref], lambda _moved: True)
        self.assertFalse(sources.checks().same_read({ref: record_store.MISSING_STAMP,
                                                     folder / "record.md": record_store.MISSING_STAMP}))


class NewestRevisionTests(unittest.TestCase):
    def test_a_revision_reader_drops_the_result_of_an_older_revision(self) -> None:
        # Each old revision of a changed list stayed in the console's memory (List 2921).
        from scripts.production import change_review, proposals_table
        from scripts.review_links import efficiency_reviews

        def saved_ranges(_path: Path, _stamp: record_store.FileStamp) -> change_review.ReviewedRanges:
            return change_review.ReviewedRanges(0, (), ())

        def saved_rows(_path: Path, _stamp: record_store.FileStamp) -> tuple[efficiency_reviews.EfficiencyLedgerRow, ...]:
            return (efficiency_reviews.EfficiencyLedgerRow(1, 0, 1, "open"),)

        def saved_index(_path: Path, _name: str, _stamp: record_store.FileStamp) -> list[list[str]]:
            return [["title", "2026-12-19"]]

        readers: tuple[tuple[str, Callable[[Path, record_store.FileStamp], object], AbstractContextManager[object]], ...] = (
            ("change review ranges", change_review._prepare_reviewed_ranges,  # pyright: ignore[reportPrivateUsage]
             patch.object(change_review, "_saved_reviewed_ranges", saved_ranges)),
            ("efficiency ledger", efficiency_reviews.efficiency_ledger_index,
             patch.object(efficiency_reviews, "_saved_efficiency_rows", saved_rows)),
            ("proposed improvements", proposals_table._indexed_proposed_improvements,  # pyright: ignore[reportPrivateUsage]
             patch.object(record_store, "load_review_source_index", saved_index)))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "list.md"
        for name, read, saved in readers:
            with self.subTest(name), saved:
                first = read(path, (1, 1, 1, 1, 1, 1))
                self.assertIs(read(path, (1, 1, 1, 1, 1, 1)), first)
                held = sys.getrefcount(first)
                _ = read(path, (2, 2, 2, 2, 2, 2))
                self.assertEqual(sys.getrefcount(first), held - 1)
