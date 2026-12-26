"""Test copies removal."""
from __future__ import annotations
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import unittest
from typing import TextIO, cast
from unittest import mock
from scripts.buildlog.store import host_name
from scripts.copies import remote_copy_records
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.copies.test_remote_copies import expected_remote_lease_columns
from scripts.lib import build_folders, copy_record, scratch
from scripts.lint import tmp_sweep
from textwrap import dedent
from scripts.message import sessions
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member
from scripts.copies.standing_copy_test_support import StandingCopyFixture


OWN_COMMITS = "the copy has commits that are not on main and that no branch, tag or rescue ref holds"


class StandingTests(StandingCopyFixture):
    def test_list_reports_tree_owner_repo_commit_busy_pid_and_target_size(self) -> None:
        mirror = remote_copy_records.RemoteMirror(self.owner_id, copies.SelectedRepository(self.source.name),
                                     'remote-host', 'mirror/mixed-records', 'former-holder')
        for layout in ('local-only', 'mixed'):
            with self.subTest(layout=layout):
                if layout == 'mixed':
                    copies.register_remote(mirror)
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    result = self.cli('list')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    line = next(line for line in result.stdout.splitlines() if str(tree) in line)
                    for value in ('copy-owner', 'origin', self.head[:7], 'busy', str(os.getpid())):
                        self.assertIn(value, line)
                    self.assertIn(f'\t{host_name()}\t', line)
                result = self.cli('list')
                self.assertEqual(result.returncode, 0, result.stderr)
                line = next(line for line in result.stdout.splitlines() if str(tree) in line)
                self.assertIn('idle', line)
                self.assertRegex(line, r'\s\d+(?:\.\d+)?[KMGTPE]?B?\s*$')
                lines = result.stdout.splitlines()
                columns = lines[0].split('	')
                self.assertEqual(columns, ['number', 'owner', 'repository', 'host', 'path', 'session',
                                           'commit', 'state', 'holder_pid', 'target'])
                rows = [dict(zip(columns, row.split('	'), strict=True)) for row in lines[1:]]
                self.assertEqual([row['number'] for row in rows], ['1'] if layout == 'local-only' else ['1', '2'])
                if layout == 'mixed':
                    remote = next(row for row in rows if row['path'] == mirror.path)
                    self.assertEqual((remote['owner'], remote['repository'], remote['host']),
                                     ('copy-owner', self.source.name, 'remote-host'))
                    self.assertEqual((remote['state'], remote['session'], remote['holder_pid']),
                                     expected_remote_lease_columns('idle', '-', '-'))

    def test_list_owner_display_preserves_gate_folder_names(self) -> None:
        for staff_read in ('readable', 'unreadable'):
            with self.subTest(staff=staff_read), ExitStack() as contexts:
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    _ = staff.rename(staff.StaffId(self.owner_id), 'renamed')
                    if staff_read == 'unreadable':
                        _ = cast(object, contexts.enter_context(mock.patch.dict(os.environ, {'STAFF_FILE': str(self.base)})))
                    before = self.snapshot(tree)
                    result = self.cli('list')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(tree.name, '1')
                    self.assertEqual(self.snapshot(tree), before)
                    self.assertIn(f"\t{tree.parent.name}\t", result.stdout)

    def test_remove_refuses_busy_tree_then_deletes_both_idle_trees_and_repeats(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                result = self.cli('remove', '--repo', str(self.source))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([line.split(': ', 1)[0] for line in result.stdout.splitlines()],
                                 [f'selected {first}', f'kept {first}', f'selected {second}', f'kept {second}'])
                self.assertTrue(first.is_dir())
                self.assertTrue(second.is_dir())
                self.assertEqual(build_folders.build_folder_state(first), 'held')
                self.assertEqual(build_folders.build_folder_state(second), 'held')
        result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         [f'selected {first}', f'removed {first}', f'selected {second}', f'removed {second}'])
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        repeated = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout.splitlines(), [
            "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
        ])

    def test_remove_reports_selected_and_removed_copies(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as numbered:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="worker", branch="worker") as workspace:
            pass
        mirror = remote_copy_records.RemoteMirror(self.owner_id, copies.SelectedRepository(self.source.name),
                                     "remote-host", "mirror/worker", "fixture")
        copies.register_remote(mirror)

        with mock.patch.object(copies, "request_mirror_removal") as request:
            result = self.cli("remove")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"selected {numbered}",
            f"removed {numbered}",
            f"selected {mirror.host}:{mirror.path}",
            f"removed {mirror.host}:{mirror.path}",
            f"selected {workspace}",
            f"removed {workspace}",
        ])
        request.assert_called_once_with(mirror, mode=copies.MirrorRemovalMode.REMOVE,
                                        retirement=remote_copy_records.ORDINARY_COPY_REMOVAL)
        self.assertFalse(numbered.exists())
        self.assertFalse(workspace.exists())
        self.assertFalse(remote_copy_records.remote_record_path(mirror).exists())

    def check_kept_copy(self, change: str, reason: str) -> None:
        """Check that both commands keep the file and its copy."""
        for named in (False, True):
            with self.subTest(change=change, named=named):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    pass
                _ = (tree / change).write_text("only here\n")
                result = self.cli("remove", *(("--copy", str(tree)) if named else ()))
                kept = f"kept {tree}: {reason}\n"
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (2, "", f"copies: {kept}") if named else (0, f"selected {tree}\n{kept}", ""))
                self.assertTrue(build_folders.lease_path(tree).is_file())
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
                self.assertEqual((tree / change).read_text(), "only here\n")
                (tree / change).unlink()
                _ = self.git(tree, "checkout", "-q", "--", ".")

    def test_both_remove_commands_keep_a_copy_with_a_commit_outside_main(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        _ = (tree / "tracked.txt").write_text("only here\n")
        _ = self.git(tree, "commit", "-qam", "Own work")
        head = self.git(tree, "rev-parse", "HEAD")
        date = self.git(tree, "show", "-s", "--format=%cI", head)
        output = f"only in {tree}: {head} {date} Own work\n"
        kept = (f"kept {tree}: {OWN_COMMITS}: {head[:12]}; owner: {tree.parent.name}; put each commit on a branch, "
                + "or name its full hash with copies.py remove --copy PATH --not-needed\n")
        for arguments, expected in (((), (0, f"{output}selected {tree}\n{kept}", "")),
                                    (("--copy", str(tree)), (2, output, f"copies: {kept}"))):
            with self.subTest(arguments=arguments):
                result = self.cli("remove", *arguments)
                self.assertEqual((result.returncode, result.stdout, result.stderr), expected)
                self.assertTrue(build_folders.lease_path(tree).is_file())
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), head)

    def test_both_remove_commands_keep_a_copy_with_a_changed_file(self) -> None:
        self.publish_head()
        self.check_kept_copy("tracked.txt", "the worktree has tracked or untracked changes")

    def test_both_remove_commands_keep_a_copy_with_an_untracked_file(self) -> None:
        self.publish_head()
        self.check_kept_copy("new.txt", "the worktree has tracked or untracked changes")

    def test_both_remove_commands_keep_a_copy_with_an_ignored_file_that_no_tool_makes(self) -> None:
        self.publish_head()
        self.check_kept_copy("ignored.txt", "the worktree has ignored files that no build or tool makes again")

    def copy_with_own_commits(self, *, amend: bool = False) -> tuple[Path, list[str]]:
        """Commit in an idle copy, then check the published commit out again."""
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        _ = (tree / "tracked.txt").write_text("own work\n")
        _ = self.git(tree, "commit", "-qam", "Own work")
        commits = [self.git(tree, "rev-parse", "HEAD")]
        if amend:
            _ = self.git(tree, "commit", "-q", "--amend", "-m", "Own work again")
            commits.append(self.git(tree, "rev-parse", "HEAD"))
        _ = self.git(tree, "checkout", "-q", "--detach", self.head)
        return tree, commits

    def test_both_remove_commands_keep_a_copy_whose_reflog_alone_names_its_commits(self) -> None:
        self.publish_head()
        tree, commits = self.copy_with_own_commits(amend=True)
        for arguments, status in ((("remove",), 0), (("remove", "--copy", str(tree)), 2)):
            with self.subTest(arguments=arguments):
                result = self.cli(*arguments)
                self.assertEqual(result.returncode, status, result.stderr)
                for commit, subject in zip(commits, ("Own work", "Own work again"), strict=True):
                    date = self.git(tree, "show", "-s", "--format=%cI", commit)
                    self.assertIn(f"only in {tree}: {commit} {date} {subject}\n", result.stdout)
                self.assertRegex(result.stdout + result.stderr,
                                 f"kept {tree}: {OWN_COMMITS}: "
                                 + rf"\w{{12}}, \w{{12}}; owner: {tree.parent.name}; put each commit on a branch")
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_a_branch_or_the_exact_hash_lets_a_copy_with_own_commits_go(self) -> None:
        self.publish_head()
        for way in ("branch", "not needed"):
            with self.subTest(way=way):
                tree, (commit,) = self.copy_with_own_commits()
                if way == "branch":
                    _ = self.git(self.source, "branch", "saved", commit)
                    arguments: tuple[str, ...] = ()
                else:
                    # Two commits of one second have one hash, so the branch of the first way can hold this commit.
                    _ = self.git(self.source, "branch", "-D", "saved")
                    arguments = ("--not-needed", commit)
                    refused = self.cli("remove", "--copy", str(tree), "--not-needed", commit[:12])
                    self.assertIn("is not a full commit hash", refused.stderr)
                    refused = self.cli("remove", "--copy", str(tree), *arguments, self.head)
                    self.assertIn(f"--not-needed names a commit that is not in the list of this copy: {self.head}", refused.stderr)
                    refused = self.cli("remove", *arguments)
                    self.assertIn("--not-needed applies to one copy", refused.stderr)
                    self.assertTrue(tree.is_dir())
                result = self.cli("remove", "--copy", str(tree), *arguments)
                self.assertEqual((result.returncode, result.stdout), (0, f"removed {tree}: numbered copy\n"), result.stderr)
                self.assertFalse(tree.exists())

    def test_removal_outside_main_needs_head_and_each_parent_without_a_ref(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        parent = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", self.head, "-m", "Parent")
        head = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", parent, "-m", "Child")
        _ = self.git(tree, "checkout", "-q", "--detach", head)
        for names, reason in (((), f"{head[:12]}, {parent[:12]}"), ((head,), parent[:12]), ((parent,), head[:12])):
            with self.subTest(names=names):
                arguments = ("--not-needed", *names) if names else ()
                result = self.cli("remove", "--copy", str(tree), *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"{OWN_COMMITS}: {reason};", result.stderr)
                self.assertTrue(tree.is_dir())
                if names == (head,):
                    date = self.git(tree, "show", "-s", "--format=%cI", parent)
                    self.assertEqual(result.stdout, f"only in {tree}: {parent} {date} Parent\n")
        arguments = ("remove", "--copy", str(tree), "--not-needed", head, parent)
        tracked = tree / "tracked.txt"
        _ = tracked.write_text("keep this change\n")
        result = self.cli(*arguments)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the worktree has tracked or untracked changes", result.stderr)
        self.assertEqual(tracked.read_text(), "keep this change\n")
        _ = self.git(tree, "checkout", "-q", "--", "tracked.txt")
        result = self.cli(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())

    def test_the_owner_can_name_the_commit_that_the_tool_made_of_staged_files(self) -> None:
        self.publish_head()
        _ = (self.source / "tracked.txt").write_text("staged change\n")
        _ = (self.source / "staged.txt").write_text("staged file\n")
        _ = self.git(self.source, "add", "tracked.txt", "staged.txt")
        with copies.standing(self.owner_id, self.source, copies.StagedSource(copies.staged_tree(self.source))) as tree:
            pass
        head = self.git(tree, "rev-parse", "HEAD")
        self.assertEqual(self.git(tree, "show", "-s", "--format=%s", head), "copies: staged source")
        # The fixture can save the staged commit during checkout. Leave only the copy to hold it.
        refs = self.git(tree, "for-each-ref", "--format=%(refname)", "--contains", head, "refs/rescue/")
        for ref in refs.splitlines():
            _ = self.git(tree, "update-ref", "-d", ref)
        refused = self.cli("remove", "--copy", str(tree))
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn(f"{OWN_COMMITS}: {head[:12]};", refused.stderr)
        result = self.cli("remove", "--copy", str(tree), "--not-needed", head)
        self.assertEqual((result.returncode, result.stdout), (0, f"removed {tree}: numbered copy\n"), result.stderr)
        self.assertFalse(tree.exists())
        self.assertEqual((self.source / "staged.txt").read_text(), "staged file\n")

    def test_a_branch_holds_head_after_removal_with_or_without_its_hash(self) -> None:
        _ = self.git(self.source, "branch", "saved", self.head)
        for arguments in ((), ("--not-needed", self.head)):
            with self.subTest(arguments=arguments):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    pass
                result = self.cli("remove", "--copy", str(tree), *arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(tree.exists())
                self.assertEqual(self.git(self.source, "rev-parse", "refs/heads/saved^{commit}"), self.head)

    def test_a_commit_that_only_a_checkout_names_keeps_the_copy(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        commit = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Made in another place")
        for checkout in (commit, self.head):
            _ = self.git(tree, "checkout", "-q", "--detach", checkout)
        result = self.cli("remove", "--copy", str(tree))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"only in {tree}: {commit} ", result.stdout)
        self.assertTrue(tree.is_dir())
        result = self.cli("remove", "--copy", str(tree), "--not-needed", commit)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertFalse(tree.exists())

    def test_a_named_reflog_commit_does_not_discard_its_parent(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        parent = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Parent")
        child = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", parent, "-m", "Child")
        for checkout in (child, self.head):
            _ = self.git(tree, "checkout", "-q", "--detach", checkout)
        result = self.cli("remove", "--copy", str(tree), "--not-needed", child)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"only in {tree}: {parent} ", result.stdout)
        self.assertTrue(tree.is_dir())
        result = self.cli("remove", "--copy", str(tree), "--not-needed", child, parent)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertFalse(tree.exists())

    def test_copy_removal_checks_equal_changes_in_the_reflog(self) -> None:
        cases = (("equal", False), ("clean merge", False), ("conflict repair", True),
                 ("unpublished parent", True), ("named equal", False))
        for case, stays in cases:
            with self.subTest(case=case):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    pass

                def change(name: str, text: str) -> str:
                    _ = (tree / name).write_text(text + "\n")
                    _ = self.git(tree, "add", name)
                    _ = self.git(tree, "commit", "-qm", text)
                    return self.git(tree, "rev-parse", "HEAD")

                if case in ("clean merge", "conflict repair"):
                    left = change("left.txt", "Left")
                    _ = self.git(tree, "checkout", "-q", "--detach", self.head)
                    right = change("right.txt" if case == "clean merge" else "left.txt", "Right")
                    if case == "clean merge":
                        _ = self.git(tree, "merge", "-q", "-m", "Clean merge", left)
                    else:
                        with self.assertRaises(subprocess.CalledProcessError):
                            _ = self.git(tree, "merge", "-q", "-m", "Conflict", left)
                        self.assertIn("left.txt", self.git(tree, "ls-files", "-u"))
                        _ = change("left.txt", "Repair")
                    tip = self.git(tree, "rev-parse", "HEAD")
                    # Both parents are on main. Main resolves the conflict differently.
                    main_tree = "HEAD^{tree}" if case == "clean merge" else f"{left}^{{tree}}"
                    main = self.git(tree, "commit-tree", main_tree, "-p", right, "-p", left, "-m", "Main merge")
                else:
                    if case == "unpublished parent":
                        _ = change("private.txt", "Private work")
                    tip = change("equal.txt", "Same change")
                    _ = self.git(tree, "checkout", "-q", "--detach", self.head)
                    _ = change("other.txt", "Other work")
                    main = change("equal.txt", "Same change")
                self.assertNotEqual(tip, main)
                _ = self.git(tree, "update-ref", "refs/remotes/origin/main", main)
                _ = self.git(tree, "checkout", "-q", "--detach", self.head)
                arguments = ("--not-needed", tip) if case == "named equal" else ()
                result = self.cli("remove", "--copy", str(tree), *arguments)
                self.assertEqual(result.returncode, 2 if stays else 0, result.stderr)
                self.assertEqual(tree.exists(), stays)
                if stays:
                    self.assertIn(f"only in {tree}: {tip} ", result.stdout)
                    hashes = [tip]
                    if case == "unpublished parent":
                        parent = self.git(tree, "rev-parse", f"{tip}^")
                        self.assertIn(f"only in {tree}: {parent} ", result.stdout)
                        hashes.append(parent)
                    result = self.cli("remove", "--copy", str(tree), "--not-needed", *hashes)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_reflog_that_cannot_prove_the_commits_keeps_the_copy(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        reflog = Path(self.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
        entries = reflog.read_text()
        commit = self.git(self.source, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "No message in the reflog")
        entry = f"{self.head} {commit} Name <name@example.invalid> 1 +0000"
        unreadable = "2" * 40
        damaged = Path(self.git(tree, "rev-parse", "--path-format=absolute", "--git-path", f"objects/22/{'2' * 38}"))
        damaged.parent.mkdir(exist_ok=True)
        _ = damaged.write_bytes(b"")
        for case, text, reason in (("absent", None, "Git could not check the reflog of the copy"),
                                   ("empty", "", "Git could not check the reflog of the copy"),
                                   ("cut", entries + entry, "Git could not check the reflog of the copy"),
                                   ("damaged", entries + "damaged\n", "Git could not check the reflog of the copy"),
                                   ("unreadable commit", f"{entries}{self.head} {unreadable} Name <n@example.invalid> 1 +0000\tcommit: x\n",
                                    "Git could not check the reflog of the copy"),
                                   ("first entry", f"{'0' * 40} {commit} Name <n@example.invalid> 1 +0000\n",
                                    f"no branch, tag or rescue ref holds: {commit[:12]}; "),
                                   ("no message", f"{entries}{entry}\n",
                                    f"no branch, tag or rescue ref holds: {commit[:12]}; ")):
            with self.subTest(case=case):
                reflog.unlink(missing_ok=True)
                if text is not None:
                    _ = reflog.write_text(text)
                result = self.cli("remove", "--copy", str(tree))
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(reason, result.stderr)
                self.assertTrue((tree / "tracked.txt").is_file())

    def test_a_reflog_commit_whose_object_is_gone_does_not_keep_the_copy(self) -> None:
        self.publish_head()
        for case in ("only lost commits", "beside a commit that exists"):
            with self.subTest(case=case):
                tree, commits = self.copy_with_own_commits()
                reflog = Path(self.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
                text = reflog.read_text()
                lost = f"{self.head} {'1' * 40} Name <n@example.invalid> 1 +0000\tcommit: x\n"
                if case == "only lost commits":
                    _ = reflog.write_text(text.replace(commits[0], "1" * 40))
                    result = self.cli("remove", "--copy", str(tree))
                    self.assertEqual((result.returncode, result.stdout), (0, f"removed {tree}: numbered copy\n"), result.stderr)
                    self.assertFalse(tree.exists())
                else:
                    _ = reflog.write_text(text + lost)
                    result = self.cli("remove", "--copy", str(tree))
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn(f"no branch, tag or rescue ref holds: {commits[0][:12]}; ", result.stderr)
                    self.assertTrue((tree / "tracked.txt").is_file())

    def test_both_remove_commands_remove_a_clean_copy(self) -> None:
        self.publish_head()
        for arguments, printed in ((("remove",), "selected {tree}\nremoved {tree}\n"),
                                   (("remove", "--copy"), "removed {tree}: numbered copy\n")):
            with self.subTest(arguments=arguments):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                    _ = (tree / "target/CACHEDIR.TAG").write_text("a build makes this again")
                result = self.cli(*arguments, *((str(tree),) if "--copy" in arguments else ()))
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, printed.format(tree=tree), ""))
                self.assertFalse(tree.exists())

    def test_both_remove_commands_check_the_copy_again_after_the_claim(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        late = tree / "late.txt"
        check_git = build_folders.check_numbered_copy_git

        def write_late(*_arguments: object) -> object:
            self.assertEqual(build_folders.build_folder_state(tree), "held")
            _ = late.write_text("only here\n")
            return cast(object, mock.DEFAULT)

        for arguments in (("remove",), ("remove", "--copy", str(tree))):
            with (self.subTest(arguments=arguments),
                  mock.patch.object(build_folders, "check_numbered_copy_git", wraps=check_git, side_effect=write_late)):
                result = self.cli(*arguments)
                self.assertIn(f"kept {tree}: the worktree has tracked or untracked changes", result.stdout + result.stderr)
                self.assertEqual(late.read_text(), "only here\n")
                late.unlink()

    def test_remove_reports_an_empty_selection(self) -> None:
        with copies.standing("other-unit", self.source, copies.CommittedSource(self.head)) as other:
            pass
        result = self.cli("remove")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout.splitlines(), [
            "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
        ])
        self.assertTrue(other.is_dir())

    def test_remove_writes_one_build_log_row_for_each_released_copy(self) -> None:
        from scripts.buildlog import record

        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        with mock.patch.object(record, "sweep_trim") as sweep_trim, redirect_stdout(io.StringIO()) as output:
            copies.release_unit_copies(tree.parent.name, self.source)
        self.assertEqual(sweep_trim.call_args_list, [
            mock.call(str(tree), 0, "whole", "copy release", mock.ANY, outcome="intent"),
            mock.call(str(tree), mock.ANY, "whole", "copy release", mock.ANY),
        ])
        self.assertEqual(output.getvalue(), f"removed {tree}\n")
        self.assertFalse(tree.exists())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process evidence")
    def test_remove_ignores_an_unreadable_pid(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        proc = Path(tmp_sweep.PROC_DIR)
        pid = 2**22
        (proc / str(pid)).mkdir()
        (proc / "self").mkdir()
        _ = (proc / "self/status").write_text(f"NSpid:\t{os.getpid()}\n")
        scan = tmp_sweep.removal_process_paths(str(tree))
        assert isinstance(scan, tmp_sweep.ProcessUsesKnown)
        self.assertEqual(scan.unreadable_process_pids, (pid,))
        with mock.patch.object(os, "kill", return_value=None) as probe:
            removed = self.cli("remove", "--repo", str(self.source))
        probe.assert_not_called()
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(removed.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
        self.assertFalse(tree.exists())

    def test_owner_removal_deletes_a_gate_while_its_workspace_is_live(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="live", branch="worker") as tree:
            with self.assertRaises(copies.CopyError) as refusal:
                copies.remove_trees(self.owner_id)
            self.assertIn(str(tree), str(refusal.exception))
            self.assertEqual(len(str(refusal.exception).splitlines()), 1)
            self.assertTrue(gate.exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("ended_task", record.fields)

    def test_owner_removal_preserves_a_gate_and_its_busy_workspace_borrower(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name='borrower', branch='worker') as tree:
            with self.assertRaises(copies.CopyError) as refusal:
                copies.remove_trees(self.owner_id)
            self.assertIn(str(tree), str(refusal.exception))
            self.assertTrue(gate.exists())
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)
            record = scratch.task_of(tree)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn('ended_task', record.fields)

    def test_owner_removal_deletes_an_idle_workspace_before_its_gate_source(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name="borrower", branch="worker") as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        self.assertTrue(gate.exists())

    def test_owner_removal_preserves_a_gate_borrowed_by_another_owners_workspace(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace('other-unit', gate, self.head, name='borrower', branch='worker') as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertTrue(gate.exists())
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertNotIn('ended_task', record.fields)

    def test_owner_removal_reads_relative_alternates_despite_a_damaged_workspace_record(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace(self.owner_id, gate, self.head, name='borrower', branch='worker') as tree:
            pass
        objects = tree / '.git/objects'
        common = Path(self.git(gate, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
        _ = (objects / 'info/alternates').write_text(os.path.relpath(common / 'objects', objects) + '\n')
        record = tree / copy_record.RECORD
        _ = record.write_text('{invalid')
        with self.assertRaises(copies.CopyError) as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(record), str(refusal.exception))
        self.assertTrue(gate.exists())
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)

    def test_owner_removal_checks_the_borrowed_path_of_a_gate_tombstone(self) -> None:
        gate = self.idle_gate_source()
        with registered_workspace('other-unit', gate, self.head, name='borrower', branch='worker') as tree:
            pass
        legacy = self.base / 'old-gate.removing'
        legacy.mkdir(parents=True)
        _ = (legacy / 'source.txt').write_text('legacy work')
        copies.remove_trees(self.owner_id)
        self.assertTrue(gate.exists())
        self.assertEqual((legacy / 'source.txt').read_text(), 'legacy work')
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.head)

    def test_owner_removal_deletes_an_idle_repository_while_another_gate_is_busy(self) -> None:
        other = self.base / 'other-repository'
        _ = self.git(self.base, 'clone', '-q', str(self.source), str(other))
        _ = self.git(other, 'remote', 'set-url', 'origin', 'https://example.invalid/other.git')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as busy:
            with copies.standing(self.owner_id, other, copies.CommittedSource('HEAD')) as idle:
                pass
            copies.remove_trees(self.owner_id)
            self.assertTrue(idle.exists())
            self.assertEqual(build_folders.build_folder_state(idle), 'free')
            self.assertEqual(build_folders.build_folder_state(busy), 'held')
        copies.remove_trees(self.owner_id)
        self.assertTrue(busy.exists())

    def test_remove_cli_reports_a_kept_workspace_and_a_removed_gate(self) -> None:
        self.publish_head()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="live", branch="worker") as tree:
            result = self.cli("remove")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(str(tree), result.stderr)
            self.assertEqual(result.stdout.splitlines(), [f"selected {gate}", f"removed {gate}", f"selected {tree}"])
            self.assertFalse(gate.exists())
            self.assertFalse(build_folders.lease_path(gate).exists())
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_owner_removal_reports_each_workspace_with_unsaved_work_on_a_separate_line(self) -> None:
        trees: list[Path] = []
        for name in ("first", "second"):
            with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker") as tree:
                _ = (tree / "tracked.txt").write_text(f"unsaved {name}\n")
                trees.append(tree)
        with self.assertRaises(copies.CopyError) as refusal:
            copies.remove_trees(self.owner_id)
        failures = str(refusal.exception).splitlines()
        self.assertEqual(len(failures), 2, str(refusal.exception))
        for tree, failure in zip(trees, failures, strict=True):
            self.assertIn(str(tree), failure)
            self.assertIn("kept", failure)
            self.assertEqual((tree / "tracked.txt").read_text(), f"unsaved {tree.name}\n")
        refs = self.git(self.source, "for-each-ref", "--format=%(refname)", "refs/rescue/").splitlines()
        self.assertEqual(len(refs), 2)
        self.assertEqual({self.git(self.source, "show", ref + ":tracked.txt") for ref in refs},
                         {"unsaved first", "unsaved second"})

    def test_owner_removal_retries_busy_and_interrupted_trees_without_a_source(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name='removal-retry', branch='removal-retry') as tree:
            result = self.cli('remove')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('busy', result.stderr)
            self.assertTrue(tree.exists())
        with mock.patch.object(scratch, 'remove', side_effect=OSError('interrupted owner removal')):
            result = self.cli('remove')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        _ = self.git(tree, "repack", "-a", "-d")
        (tree / ".git/objects/info/alternates").unlink()
        shutil.rmtree(self.source)
        result = self.cli('remove')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())
        self.assertEqual(self.cli('remove').returncode, 0)

    def test_owner_removal_finishes_a_deleted_editable_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head,
                              name="deleted-worker", branch="worker") as tree:
            pass
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        _ = scratch.hold(tree, record.task, "keep the worker during its run")
        delete = scratch.remove

        def interrupt(path: Path) -> None:
            delete(path)
            raise OSError("interrupted after folder deletion")

        with mock.patch.object(scratch, "remove", side_effect=interrupt):
            result = self.cli("remove")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(tree.exists())
        self.assertTrue(scratch.removal_mark(tree).exists())
        result = self.cli("remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(scratch.removal_mark(tree).exists())
        self.assertNotIn(str(tree), scratch.holds())
        self.assertEqual(self.cli("remove").returncode, 0)

    def test_busy_editable_copy_identifies_its_holder(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head,
                              name="busy-worker", branch="worker") as tree:
            with mock.patch.object(sessions, "running_sessions", return_value=[]):
                result = self.cli("remove")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(str(tree), result.stderr)
            self.assertIn(f"pid {os.getpid()}", result.stderr)

    def test_repository_removal_skips_a_workspace_with_a_deleted_source(self) -> None:
        self.publish_head()
        other = ImmutableGitSeed.create(self.base / "other", "main", "Gate Tests",
                                        "gate-tests@example.invalid", {"Cargo.toml": "[workspace]\n", "other.txt": "content"}).checkout
        other = other.rename(other.with_name("unrelated-repository"))
        with registered_workspace(self.owner_id, other, "HEAD", name="other-worker", branch="worker") as kept:
            pass
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        shutil.rmtree(other)
        result = self.cli("remove", "--repo", str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())
        self.assertTrue(kept.exists())

    def test_explicit_repository_scopes_select_only_the_requested_repository(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        copies.remove_trees(self.owner_id, copies.SelectedRepository(self.source.name))
        self.assertTrue(tree.exists())
        copies.remove_trees(self.owner_id, copies.AllRepositories())

    def test_owner_removal_requires_a_repository_scope_in_the_python_api(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            pass
        for value in ("", str(self.source), self.source):
            with self.subTest(value=value), self.assertRaisesRegex(copies.CopyError, "repository scope"):
                copies.remove_trees(self.owner_id, cast(copies.RepositoryScope, cast(object, value)))
            self.assertTrue(tree.exists())
        copies.remove_trees(self.owner_id, copies.AllRepositories())
        self.assertTrue(tree.exists())

    def test_owner_removal_allows_an_ordinary_copy_with_a_crate_name(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="crate-notes", branch="notes") as tree:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())
        for stage in ("integrated", "abandoned"):
            with self.subTest(crate_stage=stage):
                name = "crate-" + stage
                terminal = copies.workspace_path(self.owner_id, self.source, name)
                active = copies.workspace_path(self.owner_id, self.source, name + "-active")
                manifest_path = self.base / (name + ".json")
                crates = {"terminal": {"checkout": str(terminal), "stage": stage},
                          "active": {"checkout": str(active), "stage": "selected"}}
                manifest = {"version": 2, "canonical": str(self.source), "base": self.head, "crates": crates}
                _ = manifest_path.write_text(json.dumps(manifest))
                with registered_workspace(self.owner_id, self.source, self.head, name=name,
                                      branch="worker", run_manifest=manifest_path):
                    pass
                with registered_workspace(self.owner_id, self.source, self.head, name=name + "-active",
                                      branch="worker", run_manifest=manifest_path):
                    pass
                with self.assertRaisesRegex(copies.CopyError, "not terminal") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(active), str(refused.exception))
                self.assertFalse(terminal.exists())
                self.assertTrue(active.exists())
                crates["active"]["stage"] = "abandoned"
                _ = manifest_path.write_text(json.dumps(manifest))
                copies.remove_trees(self.owner_id)
                self.assertFalse(active.exists())

    def test_owner_removal_preserves_a_crate_copy_without_terminal_evidence(self) -> None:
        name = "crate-recovery"
        tree = copies.workspace_path(self.owner_id, self.source, name)
        manifest_path = self.base / "crate-recovery.json"
        manifest = json.dumps({
            "version": 2, "canonical": str(self.source), "base": self.head,
            "crates": {"sample": {"checkout": str(tree), "stage": "selected"}},
        })
        _ = manifest_path.write_text(manifest)
        with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker",
                                  run_manifest=manifest_path) as worker:
            self.assertEqual(worker, tree)
        _ = scratch.hold(tree, f"gate:{name}", copies.LEGACY_WORKER_HOLD_REASON)
        scratch.hand_over(tree, self.owner_id, "gate:changed-task")
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)

        with self.subTest(evidence="blank run link"):
            _ = scratch.update_record(tree, lambda _: {**record.fields, "crate_run": ""})
            with self.assertRaisesRegex(copies.CopyError, "repair crate run link"):
                copies.remove_trees(self.owner_id)
            self.assertTrue(tree.is_dir())
            self.assertEqual(manifest_path.read_text(), manifest)
            self.assertIn(str(tree), scratch.holds())
        _ = scratch.update_record(tree, lambda _: record.fields.copy())

        for evidence in ("missing", "corrupt"):
            with self.subTest(evidence=evidence):
                if evidence == "missing":
                    manifest_path.unlink()
                else:
                    _ = manifest_path.write_text("{invalid")
                with self.assertRaisesRegex(copies.CopyError, "repair crate run") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(manifest_path), str(refused.exception))
                self.assertTrue(tree.is_dir())
            _ = manifest_path.write_text(manifest)

        with mock.patch.object(scratch, "remove", side_effect=OSError("interrupted removal")):
            with self.assertRaisesRegex(OSError, "interrupted removal"):
                scratch.remove_marked(tree)
        marker = scratch.removal_mark(tree)
        saved = marker.read_bytes()
        for missing in (tree / ".git", tree):
            with self.subTest(missing=missing.name):
                shutil.rmtree(missing)
                with self.assertRaisesRegex(copies.CopyError, "not terminal") as refused:
                    copies.remove_trees(self.owner_id)
                self.assertIn(str(manifest_path), str(refused.exception))
                self.assertEqual(marker.read_bytes(), saved)
                self.assertEqual(manifest_path.read_text(), manifest)
                self.assertEqual(tree.exists(), missing != tree)

    def test_owner_removal_preserves_a_source_with_an_adopted_borrower(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="parent", branch="worker") as parent:
            pass
        child = self.base / "adopted/borrower"
        child.mkdir(parents=True)
        copies.initialize_git(child, parent)
        _ = self.git(child, "checkout", "-q", "-B", "borrower", self.head)
        with registered_workspace("other-unit", parent, self.head, name="borrower", branch="borrower", path=child):
            pass
        with self.assertRaisesRegex(copies.CopyError, "borrowed") as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(child), str(refusal.exception))
        self.assertTrue(parent.exists())
        self.assertEqual(self.git(child, "cat-file", "-p", self.head), self.git(parent, "cat-file", "-p", self.head))
        for pending in (child, parent):
            with self.subTest(pending=pending):
                with mock.patch.object(scratch, "remove", side_effect=RuntimeError("interrupted removal")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted removal"):
                        scratch.remove_marked(pending)
                with self.assertRaisesRegex(copies.CopyError, "borrowed"):
                    copies.remove_trees(self.owner_id)
                self.assertTrue(parent.exists())
                self.assertEqual(self.git(child, "rev-parse", "HEAD"), self.head)
        copies.remove_trees("other-unit")
        copies.remove_trees(self.owner_id)
        self.assertFalse(child.exists())
        self.assertFalse(parent.exists())

    def test_owner_removal_matches_transferred_names_without_constructing_unsafe_paths(self) -> None:
        for owner in ("Verify", "unit_name"):
            with self.subTest(owner=owner):
                with registered_workspace(self.owner_id, self.source, self.head, name=owner, branch="worker") as tree:
                    pass
                record = scratch.task_of(tree)
                assert isinstance(record, copy_record.Registered)
                scratch.hand_over(tree, owner, record.task)
                copies.remove_trees(owner)
                self.assertFalse(tree.exists())
        for owner in ("../escape", str(self.base / "outside")):
            with self.subTest(owner=owner), mock.patch.object(copies, "workspace_path", side_effect=AssertionError("unsafe path")):
                copies.remove_trees(owner)

    def test_owner_removal_finds_adopted_copies_with_a_changed_hold_reason(self) -> None:
        tree = self.base / "adopted/worker"
        tree.mkdir(parents=True)
        copies.initialize_git(tree, self.source)
        _ = self.git(tree, "checkout", "-q", "-B", "worker", self.head)
        with registered_workspace(self.owner_id, self.source, self.head, name="adopted", branch="worker", path=tree):
            pass
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        scratch.hand_over(tree, "Next_unit", record.task)
        _ = scratch.hold(tree, record.task, "a different hold reason")
        copies.remove_trees("Next_unit")
        self.assertFalse(tree.exists())
        self.assertNotIn(str(tree), scratch.holds())

    def test_owner_transfer_after_selection_preserves_the_new_owners_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="transfer", branch="worker") as tree:
            pass
        select_workspaces = copies.owned_workspaces

        def transfer(owner: str, repo: copies.RepositoryScope) -> list[tuple[Path, copy_record.Registered]]:
            selected = select_workspaces(owner, repo)
            scratch.hand_over(tree, "next-unit", selected[0][1].task)
            return selected

        with mock.patch.object(copies, "owned_workspaces", side_effect=transfer):
            with self.assertRaisesRegex(copies.CopyError, "changed"):
                copies.remove_trees(self.owner_id)
        self.assertTrue(tree.exists())
        record = scratch.task_of(tree)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["owner_unit"], "next-unit")
        self.assertNotIn("ended_task", record.fields)

    def test_owner_removal_deletes_borrowers_before_their_sources(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="a-parent", branch="worker") as parent:
            pass
        with registered_workspace(self.owner_id, parent, self.head, name="z-child", branch="worker") as child:
            pass
        copies.remove_trees(self.owner_id)
        self.assertFalse(child.exists())
        self.assertFalse(parent.exists())

    def test_owner_removal_preserves_an_external_borrower_and_does_not_end_a_busy_copy(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name="a-source", branch="worker") as parent:
            with self.assertRaisesRegex(copies.CopyError, "busy"):
                copies.remove_trees(self.owner_id)
            record = scratch.task_of(parent)
            assert isinstance(record, copy_record.Registered)
            self.assertNotIn("ended_task", record.fields)
        with registered_workspace("other-unit", parent, self.head, name="borrower", branch="worker") as child:
            pass
        with self.assertRaisesRegex(copies.CopyError, "borrowed"):
            copies.remove_trees(self.owner_id)
        self.assertTrue(parent.exists())
        self.assertTrue(child.exists())

    def test_owner_removal_refuses_a_damaged_record_until_repaired(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            pass
        with registered_workspace(self.owner_id, self.source, self.head, name="damaged", branch="worker") as tree:
            pass
        path = tree / copy_record.RECORD
        record = path.read_text()
        _ = path.write_text("{invalid")
        with self.assertRaisesRegex(copies.CopyError, "repair record") as refusal:
            copies.remove_trees(self.owner_id)
        self.assertIn(str(path), str(refusal.exception))
        self.assertTrue(tree.exists())
        self.assertTrue(gate.exists())
        _ = path.write_text(record)
        copies.remove_trees(self.owner_id)
        self.assertFalse(tree.exists())

    def test_invalid_owner_refuses_without_creating_a_tree(self) -> None:
        for owner in ("../escape", "Verify", "unit/name", "-unit", ""):
            with self.subTest(owner=owner):
                with self.assertRaises(copies.CopyError), copies.standing(owner, self.source, copies.CommittedSource("HEAD")):
                    self.fail("invalid owner started a tree")
                self.assertFalse(self.gates.exists())

    def test_underscore_owner_succeeds_in_a_numbered_copy(self) -> None:
        member = fixture_member("unit", name="unit_name",
            parent=next(row.id for row in staff.local_snapshot().rows if row.kind == "showrunner"))
        result_file = self.base / "command-owner"
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": member.current_session, "CODEX_THREAD_ID": ""}):
            result = self.run_cli(command=(
                "sh", "-euc", """printf '["%s", "%s"]' "$COPIES_STEP_OWNER" "$(pwd -P)" > "$1\"""", "writer",
                str(result_file)))
        self.assertEqual(result.returncode, 0, result.stderr)
        owner, checkout = cast(list[str], json.loads(result_file.read_text()))
        self.assertEqual(owner, str(member.id))
        self.assertEqual(Path(checkout), self.gates.with_name("unit_name") / "1")
        self.assertEqual(build_folders.build_folder_state(Path(checkout)), "free")
        with copies.standing(owner, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(tree, self.gates.with_name("unit_name") / "1")
        self.assertFalse(self.gates.exists())

    def test_record_is_local_metadata_and_repeated_use_preserves_tree(self) -> None:
        with copies.standing(self.owner_id, str(self.source), copies.CommittedSource(self.head)) as tree:
            stable = (tree / 'stable.txt').stat()
            record = self.lease(tree)
            self.assertEqual(record['unit'], self.gates.name)
            self.assertEqual(record['repository'], 'origin')
            self.assertEqual(record['commit'], self.head)
            self.assertEqual(record['pid'], os.getpid())
            self.assertIsInstance(record['last_use'], str)
            self.assertEqual(self.git(tree, 'status', '--porcelain'), '')
            self.assertFalse((tree / '.gate.json').exists())
            self.assertTrue(tree.with_name(tree.name + '.lease.json').is_file())
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual((reused / 'stable.txt').stat().st_mtime_ns, stable.st_mtime_ns)
            self.assertEqual(self.git(reused, 'status', '--porcelain'), '')
        self.assertEqual(list((self.base / 'workspaces').glob('**/.scratch.json')), [])

    def test_interrupted_first_record_publication_preserves_the_unregistered_folder(self) -> None:
        source = self.source

        def interrupted_standing() -> int:
            # This runs in the forked child only, so the replaced os.replace never reaches the test process.
            replace = os.replace

            def interrupt(path: str | os.PathLike[str], destination: str | os.PathLike[str], *,
                          src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
                if str(destination).endswith(".lease.json"):
                    os._exit(19)
                replace(path, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

            # build_folders calls os.replace, as the old child program replaced it.
            os.replace = interrupt
            with copies.standing(copies.caller_owner(), source, copies.CommittedSource("HEAD")):
                pass
            return 0

        interrupted = self.forked(interrupted_standing)
        self.assertEqual(interrupted.returncode, 19, interrupted.stderr)
        tree = self.gates / '1'
        self.assertFalse(tree.with_name(tree.name + '.lease.json').exists())
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as recovered:
            self.assertEqual(recovered, tree.with_name("2"))
            self.assertEqual(self.git(recovered, "rev-parse", "HEAD"), self.head)
            self.assertTrue(self.lease(recovered)["ready"])
        self.assertTrue(tree.is_dir())
        self.assertFalse(tree.with_name(tree.name + ".lease.json").exists())

    def test_interrupted_remove_finishes_even_after_record_is_deleted(self) -> None:
        with registered_workspace(self.owner_id, self.source, self.head, name='deleted-record', branch='deleted-record') as tree:
            pass
        def interrupt(path: Path) -> None:
            (path / copy_record.RECORD).unlink()
            raise OSError('interrupted directory removal')
        with mock.patch.object(scratch, 'remove', side_effect=interrupt):
            result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsInstance(scratch.pending_removal(tree), copy_record.Registered)
        result = self.cli('remove', '--repo', str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())

    def test_relocated_source_keeps_the_old_copy_and_uses_a_new_copy(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            cache = tree / 'target/compiled'
            _ = cache.write_text('warm')
        relocated = self.base / 'relocated' / self.source.name
        relocated.parent.mkdir()
        _ = self.source.rename(relocated)
        _ = self.git(relocated, 'worktree', 'repair', str(tree))
        with copies.standing(self.owner_id, relocated, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree.with_name("2"))
            self.assertEqual(cache.read_text(), "warm")
            self.assertFalse((reused / "target/compiled").exists())
            self.assertEqual(self.git(reused, "rev-parse", "--path-format=absolute", "--git-common-dir"), str(relocated / ".git"))
            self.assertEqual(self.git(reused, 'remote', 'get-url', 'origin'), self.git(relocated, 'remote', 'get-url', 'origin'))

    def test_replacement_source_keeps_the_copy_with_missing_git_metadata(self) -> None:
        origin = self.git(self.source, 'remote', 'get-url', 'origin')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            cache = tree / 'target/compiled'
            _ = cache.write_text('warm')
        shutil.rmtree(self.source)
        _ = self.git(self.base, 'clone', '-q', '--branch', 'main', origin, str(self.source))
        self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'), self.published)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource("HEAD")) as fresh:
            self.assertEqual(fresh, tree.with_name("2"))
            self.assertEqual(self.git(fresh, "rev-parse", "HEAD"), self.published)
            self.assertFalse((fresh / "target/compiled").exists())
        self.assertEqual(cache.read_text(), 'warm')
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_caller_oserror_passes_through_without_conversion(self) -> None:
        failure = OSError("caller failed writing its own output")
        with self.assertRaises(OSError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)):
                raise failure
        self.assertIs(raised.exception, failure)

    def test_post_use_failure_has_distinct_error_and_preserves_caller_failure(self) -> None:
        failure = ValueError('workspace verdict failed')
        tree = copies.workspace_path(self.owner_id, self.source, 'refresh')
        with mock.patch.object(copies, 'mark_target', side_effect=OSError('refresh failed')):
            with self.assertRaises(copies.PostUseError) as raised:
                with registered_workspace(self.owner_id, self.source, self.head, name='refresh', branch='refresh') as held:
                    self.assertEqual(held, tree)
                    raise failure
        self.assertIs(raised.exception.caller_error, failure)
        with scratch.busy_locks(tree, create=False) as idle:
            self.assertTrue(idle)
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

        copy = self.gates / "1"
        for verdict in ("green", "red"):
            with self.subTest(verdict=verdict):
                with ExitStack() as patches, self.assertRaises(copies.PostUseError) as raised:
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as held:
                        self.assertEqual(held, copy)
                        _ = patches.enter_context(mock.patch("scripts.lib.build_folders._write_lease",
                            side_effect=OSError("lease release failed")))
                        if verdict == "red":
                            raise failure
                self.assertIs(raised.exception.caller_error, failure if verdict == "red" else None)
                self.assertIn("lease release failed", str(raised.exception))
                self.assertTrue(copy.exists())
                self.assertEqual(build_folders.build_folder_state(copy), "free")

    def test_initial_record_names_requested_commit_before_git_initialization(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        binaries = self.base / "bin"
        binaries.mkdir()
        marker = self.base / "lease-before-checkout"
        fake = binaries / "git"
        _ = fake.write_text(dedent(f"""\
            #!/bin/sh
            if [ "$1" = -C ] && [ "$3" = checkout ]; then
                {shlex.quote(sys.executable)} - "$2" <<'PYTHON' || exit "$?"
            import json, os, pathlib, sys
            path = pathlib.Path(sys.argv[1])
            lease = json.loads(path.with_name(path.name + '.lease.json').read_text())
            assert lease['commit'] == os.environ['COPY_TEST_COMMIT']
            pathlib.Path(os.environ['COPY_TEST_MARKER']).write_text(lease['commit'])
            PYTHON
            fi
            exec {shlex.quote(real_git)} "$@"
            """))
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "COPY_TEST_MARKER": str(marker), "COPY_TEST_COMMIT": self.head}):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(marker.read_text(), self.head)
        git = copies.git
        partial = self.base / "partial-clone"
        partial.mkdir()

        def failed_clone(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if arguments[:1] == ("clone",):
                stage = Path(arguments[-1])
                self.assertEqual(stage.parent, partial)
                _ = (stage / "partial").write_text("unfinished clone")
                raise copies.CopyError("clone failed")
            return git(repo, *arguments, data=data)

        with mock.patch.object(copies, "git", side_effect=failed_clone), \
             self.assertRaisesRegex(copies.CopyError, "clone failed"):
            copies.initialize_git(partial, self.source)
        self.assertEqual(list(partial.iterdir()), [])

    def test_claim_state_distinguishes_owned_and_busy_checkout(self) -> None:
        tree = self.gates / "1"
        with copies.claim_tree(tree, create=True) as first:
            self.assertIs(first, copies.ClaimState.ACQUIRED)
            with copies.claim_tree(tree, create=False) as second:
                self.assertIs(second, copies.ClaimState.BUSY)
        with copies.claim_tree(tree, create=False) as released:
            self.assertIs(released, copies.ClaimState.ACQUIRED)

    def test_applied_untracked_files_have_current_mtime_and_preserve_mode(self) -> None:
        source = self.source / "untracked-build-input"
        _ = source.write_text("new source contents")
        source.chmod(0o755)
        os.utime(source, (1, 1))
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(self.head, self.source)) as tree:
            applied = tree / source.name
            self.assertEqual(applied.read_text(), "new source contents")
            self.assertGreater(applied.stat().st_mtime_ns, source.stat().st_mtime_ns)
            self.assertEqual(applied.stat().st_mode & 0o777, 0o755)

    def test_each_git_step_uses_runtime_timeout_and_next_use_resets(self) -> None:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        assert real_git is not None
        wrappers = self.base / "bin"
        wrappers.mkdir()
        wrapper = wrappers / "git"
        fifo = self.base / "git-timeout"
        os.mkfifo(fifo)
        _ = wrapper.write_text(dedent(f"""\
            #!/bin/sh
            for arg do
                if [ "$arg" = "$GATE_TEST_BLOCK" ]; then
                    read -r line < {shlex.quote(str(fifo))}
                fi
            done
            exec {shlex.quote(real_git)} "$@"
            """))
        wrapper.chmod(0o755)
        for step in ("clone", "fetch", "checkout", "clean", "apply", "merge"):
            with self.subTest(step=step):
                self.write_config({**self.settings, "git_timeout_seconds": "0.1"})
                with mock.patch.dict(os.environ, {"PATH": str(wrappers) + os.pathsep + os.environ["PATH"],
                                                  "GATE_TEST_BLOCK": step}):
                    with self.assertRaisesRegex(copies.CopyError, f"git {step}.*timed out after 0.1"):
                        _ = copies.git(self.source, step)
        self.write_config(self.settings)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), self.head)

    def test_copy_preparation_errors_name_the_git_command_and_stderr_before_use(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        wrappers = self.base / "bin"
        wrappers.mkdir()
        wrapper = wrappers / "git"
        _ = wrapper.write_text(dedent(f"""\
            #!/bin/sh
            for arg do
                if [ "$arg" = "$COPY_TEST_FAIL" ]; then
                    printf '%s\\n' 'fixture copy Git failure' >&2
                    exit 47
                fi
            done
            exec {shlex.quote(real_git)} "$@"
            """))
        wrapper.chmod(0o755)
        for step in ("add", "checkout", "clean"):
            with self.subTest(step=step):
                with mock.patch.dict(os.environ, {"PATH": str(wrappers) + os.pathsep + os.environ["PATH"],
                                                  "COPY_TEST_FAIL": step}):
                    with self.assertRaises(copies.CopyError) as refused:
                        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)):
                            self.fail("a copy preparation failure reached the caller")
                self.assertIn(step, str(refused.exception))
                self.assertIn("fixture copy Git failure", str(refused.exception))
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as recovered:
                    self.assertEqual(self.git(recovered, "rev-parse", "HEAD"), self.head)

    def test_merge_origin_ref_fetches_upstream_even_when_source_tracking_is_stale(self) -> None:
        incoming = self.incoming()
        _ = self.git(self.source, "push", "-q", "origin", "incoming")
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/incoming", self.published)
        before = self.git(self.source, "rev-parse", "origin/incoming")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head), merge=copies.MergeRevision("origin/incoming")) as tree:
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
        self.assertEqual(self.git(self.source, "rev-parse", "origin/incoming"), before)

    def test_merge_relative_origin_fetches_upstream_main_from_source_directory(self) -> None:
        incoming = self.incoming()
        _ = self.git(self.source, "push", "-q", "origin", "incoming:main")
        origin = self.git(self.source, "remote", "get-url", "origin")
        relative = os.path.relpath(origin, self.source)
        _ = self.git(self.source, "remote", "set-url", "origin", relative)
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/main", self.published)

        result = self.forked_copies(
            "run", "--repo", str(self.source), "--commit", "HEAD", "--item", "L2467",
            "--merge", "origin/main", "--", "sh", "-c", "git rev-parse HEAD^2; cat incoming.txt")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [incoming, "merged content"])
        self.assertEqual(list((self.base / "temporary").iterdir()), [])
        self.assertEqual(self.git(self.source, "rev-parse", "origin/main"), self.published)
        self.assertEqual(self.git(self.source, "remote", "get-url", "origin"), relative)

    def test_command_keeps_busy_lock_after_wrapper_is_killed(self) -> None:
        command = ("import os,sys; output=open('/proc/'+str(os.getppid())+'/fd/1','w'); "
                   "print(os.getpid(), os.getcwd(), file=output, flush=True); sys.stdin.read(1)")
        wrapper = """import pathlib,sys
from scripts.copies import copies
from scripts.production import checkpoint_gate
with copies.standing(copies.caller_owner(), pathlib.Path(sys.argv[1]), copies.CommittedSource('HEAD')) as tree:
    checkpoint_gate.run_test_command([sys.executable, '-c', sys.argv[2]], tree)
"""
        arguments = [sys.executable, "-c", wrapper, str(self.source), command]
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertIsNotNone(process.stdout)
            output = cast(TextIO, process.stdout)
            self.assertTrue(select.select([output], [], [], 10)[0], "command did not start")
            pid, checkout = output.readline().strip().split(" ", 1)
            child = int(pid)
            # The wrapper cannot remove its copy after a kill; the test folder removes it.
            self.assertTrue(Path(checkout).is_relative_to(self.gates), checkout)
            process.kill()
            _ = process.wait(timeout=10)
            os.kill(child, 0)
            first = self.gates / "1"
            self.assertEqual(build_folders.build_folder_state(first), "held",
                             "wrapper death released a surviving command's checkout")
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(second, first.with_name("2"))
        finally:
            if process.stdin is not None:
                _ = process.stdin.write("x")
                process.stdin.close()
                process.stdin = None
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=10)


if __name__ == "__main__":
    _ = unittest.main()
