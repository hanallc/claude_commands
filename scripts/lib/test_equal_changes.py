"""Check the proof that main has the changes of a branch tip in other commits, with real Git repositories."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.lib import equal_changes
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE, commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

TEXT = "".join(f"line {number}\n" for number in range(1, 31))
BLOCK = "start\none\ntwo\nthree\nfour\nend\n"


class EqualChangesTests(unittest.TestCase):
    repository: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="equal-changes-test-"))).resolve()
        self.repository = base / "repository"
        self.environment = {**fixture_git_environment(base), **NO_DETACHED_MAINTENANCE}
        _ = subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.repository)], check=True,
                           env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        self.write("text", TEXT)
        self.write("blocks", BLOCK * 6)
        self.write("binary", b"\0\1\2")
        _ = self.commit("Start")
        _ = self.git("switch", "-q", "-c", "work")

    def git(self, *arguments: str, status: int = 0) -> str:
        result = subprocess.run(["git", "-C", str(self.repository), *arguments], env=self.environment, check=False,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout.strip()

    def write(self, name: str, content: str | bytes) -> None:
        path = self.repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def commit(self, message: str) -> str:
        return commit_repository(self.repository, message, env=self.environment)

    def on_main(self) -> bool:
        return equal_changes.on_main(self.repository, "work", "main")

    def change_main(self, name: str, content: str | bytes) -> None:
        """Commit one file on main. The work branch stays checked out."""
        _ = self.git("switch", "-q", "main")
        self.write(name, content)
        _ = self.commit(f"Change {name}")
        _ = self.git("switch", "-q", "work")

    def pick(self, *commits: str) -> None:
        """Make the commits again on a main that has other work."""
        self.change_main("other", "other work\n")
        _ = self.git("switch", "-q", "main")
        _ = self.git("cherry-pick", *commits)
        _ = self.git("switch", "-q", "work")

    def change_all_kinds(self) -> list[str]:
        """Make commits with a text change, a new file, a mode, a removal, a binary change and no last line end."""
        self.write("text", TEXT.replace("line 15\n", "new line 15\n"))
        self.write("folder/new file", "new\n")
        first = self.commit("Change a text and add a file")
        (self.repository / "text").chmod(0o755)
        (self.repository / "blocks").unlink()
        self.write("binary", b"\0\1\3")
        second = self.commit("Change a mode and a binary file, and remove a file")
        self.write("folder/new file", "new\nend")
        return [first, second, self.commit("Remove the last line end")]

    def test_cherry_picked_commits_are_on_main(self) -> None:
        commits = self.change_all_kinds()
        self.assertFalse(self.on_main())
        # The changed lines are at other line numbers on main.
        self.change_main("text", "first\n" + TEXT)
        self.pick(*commits)
        self.assertTrue(self.on_main())

    def test_one_commit_that_is_not_on_main_gives_no_proof(self) -> None:
        commits = self.change_all_kinds()
        self.pick(*commits[:-1])
        self.assertFalse(self.on_main())

    def test_a_small_difference_gives_no_proof(self) -> None:
        old, new = "line 15\n", "new line 15\n"
        cases: dict[str, tuple[str, str | bytes, str | bytes]] = {
            "space": ("text", TEXT.replace(old, new), TEXT.replace(old, "new  line 15\n")),
            "space at the end": ("text", TEXT.replace(old, new), TEXT.replace(old, "new line 15 \n")),
            "carriage return": ("text", TEXT.replace(old, new), TEXT.replace(old, "new line 15\r\n")),
            "last line end": ("text", TEXT + "end\n", TEXT + "end"),
            "context": ("text", TEXT.replace(old, new), TEXT.replace(old, new).replace("line 14\n", "line  14\n")),
            "binary byte": ("binary", b"\0\1\3", b"\0\1\4"),
            "file name": ("new", "new\n", "new\n"),
        }
        for case, (name, work, main) in cases.items():
            with self.subTest(case=case):
                _ = self.git("switch", "-q", "-C", "work", "main")
                self.write(name, work)
                _ = self.commit("Change a file")
                self.change_main("other name" if case == "file name" else name, main)
                self.assertFalse(self.on_main())
                _ = self.git("branch", "-q", "-f", "main", "main~1")

    def test_another_context_line_gives_no_proof(self) -> None:
        self.change_main("text", TEXT.replace("line 14\n", "line  14\n"))
        self.write("text", TEXT.replace("line 15\n", "new line 15\n"))
        _ = self.commit("Change a line")
        self.change_main("text", TEXT.replace("line 14\nline 15\n", "line  14\nnew line 15\n"))
        self.assertFalse(self.on_main())

    def test_another_file_mode_gives_no_proof(self) -> None:
        self.write("new", "new\n")
        (self.repository / "new").chmod(0o755)
        _ = self.commit("Add a program")
        self.change_main("new", "new\n")
        self.assertFalse(self.on_main())

    def test_the_same_lines_at_another_place_give_no_proof(self) -> None:
        # Both patches have the same lines and the same patch id, but they change different blocks.
        changed = BLOCK.replace("two\n", "two\nadded\n")
        self.write("blocks", BLOCK * 2 + changed + BLOCK * 3)
        _ = self.commit("Change the third block")
        self.change_main("blocks", BLOCK * 3 + changed + BLOCK * 2)
        self.assertFalse(self.on_main())
        with mock.patch.object(equal_changes, "_occurs_once", return_value=True):
            self.assertTrue(self.on_main())

    def test_lines_that_only_main_has_at_two_places_give_no_proof(self) -> None:
        changed = TEXT.replace("line 15\n", "new line 15\n")
        self.write("text", changed)
        _ = self.commit("Change a line")
        self.change_main("text", TEXT * 2)
        self.change_main("text", TEXT + changed)
        self.assertFalse(self.on_main())
        with mock.patch.object(equal_changes, "_occurs_once", return_value=True):
            self.assertTrue(self.on_main())

    def test_the_same_lines_below_another_heading_give_no_proof(self) -> None:
        values = "  host: db\n  user: app\n  pool: 5\n  port: 1\n  ssl: on\n  retry: 3\n  log: off\n"
        changed = values.replace("port: 1", "port: 2")
        self.change_main("ports", "dev:\n" + values)
        _ = self.git("merge", "-q", "--ff-only", "main")
        self.write("ports", "dev:\n" + changed)
        _ = self.commit("Change the port of dev")
        self.change_main("ports", "prod:\n" + values)
        self.change_main("ports", "prod:\n" + changed)
        self.assertFalse(self.on_main())

    def test_a_change_that_the_branch_makes_two_times_needs_two_commits_on_main(self) -> None:
        self.write("text", TEXT.replace("line 15\n", "new line 15\n"))
        change = self.commit("Change a line")
        _ = self.git("revert", "--no-edit", change)
        revert = self.git("rev-parse", "HEAD")
        _ = self.git("cherry-pick", change)
        self.pick(change, revert)
        self.assertFalse(self.on_main())
        _ = self.git("switch", "-q", "main")
        _ = self.git("cherry-pick", change)
        self.assertTrue(self.on_main())

    def test_an_empty_commit_gives_no_proof(self) -> None:
        self.pick(*self.change_all_kinds())
        _ = self.git("commit", "-q", "--allow-empty", "-m", "Say something")
        self.assertFalse(self.on_main())

    def test_a_root_commit_gives_no_proof(self) -> None:
        _ = self.git("switch", "-q", "--orphan", "alone")
        self.write("alone", "alone\n")
        _ = self.commit("Start again")
        with mock.patch.object(equal_changes, "_are_clean_merges", return_value=True):
            self.assertFalse(equal_changes.on_main(self.repository, "alone", "main"))

    def test_a_clean_merge_of_main_is_proved_and_writes_nothing(self) -> None:
        self.change_main("text", TEXT.replace("line 2\n", "main 2\n"))
        self.write("text", TEXT.replace("line 18\n", "work 18\n"))
        work = self.commit("Change a line")
        _ = self.git("merge", "-q", "--no-edit", "main")
        self.assertFalse(self.on_main())
        self.pick(work)
        objects = self.git("count-objects", "-v")
        # Without a private folder, Git makes a temporary folder here and removes it. The time of the folder then changes.
        folder = self.repository / ".git/objects"
        os.utime(folder, (0, 0))
        self.assertTrue(self.on_main())
        self.assertEqual(folder.stat().st_mtime, 0)
        self.assertEqual(self.git("count-objects", "-v"), objects)
        self.assertEqual([path.name for path in folder.glob("tmp*")], [])

    def test_a_merge_with_a_hand_change_gives_no_proof(self) -> None:
        self.change_main("other", "other work\n")
        _ = self.git("merge", "-q", "--no-ff", "--no-commit", "main")
        self.write("text", TEXT + "hand change\n")
        _ = self.commit("Merge main")
        self.assertFalse(self.on_main())

    def test_a_merge_with_a_conflict_gives_no_proof(self) -> None:
        changes: dict[str, tuple[str, str | bytes, str | bytes, str | bytes]] = {
            "text": ("text", TEXT.replace("line 15\n", "work 15\n"), TEXT.replace("line 15\n", "main 15\n"),
                     TEXT.replace("line 15\n", "both 15\n")),
            # Git leaves the binary file of the branch in the checkout, so the person commits the tree that Git made.
            "binary": ("binary", b"\0work", b"\0main", b"\0work"),
        }
        for case, (name, work, main, resolved) in changes.items():
            with self.subTest(case=case):
                _ = self.git("switch", "-q", "-C", "work", "main")
                self.write(name, work)
                commit = self.commit("Change a file")
                self.change_main(name, main)
                _ = self.git("merge", "-q", "main", status=1)
                self.write(name, resolved)
                _ = self.commit("Merge main")
                # Put the change of the branch on main too, so only the merge can stop the proof.
                self.change_main(name, self.git("show", f"{commit}~1:{name}") + "\n" if case == "text" else b"\0\1\2")
                _ = self.git("switch", "-q", "main")
                _ = self.git("cherry-pick", commit)
                _ = self.git("switch", "-q", "work")
                self.assertFalse(self.on_main())
                with mock.patch.object(equal_changes, "_are_clean_merges", return_value=True):
                    self.assertTrue(self.on_main())

    def test_the_attributes_of_a_checkout_do_not_change_the_result(self) -> None:
        self.write("text", TEXT.replace("line 15\n", "work 15\n"))
        work = self.commit("Change a line")
        self.change_main("text", TEXT.replace("line 15\n", "main 15\n"))
        _ = self.git("merge", "-q", "main", status=1)
        # A person writes the text that a union merge makes.
        self.write("text", TEXT.replace("line 15\n", "work 15\nmain 15\n"))
        _ = self.commit("Merge main")
        # The old and the new blob on main are not the blobs of the branch.
        self.change_main("text", "first\n" + TEXT)
        self.pick(work)
        other = self.repository.with_name("other")
        _ = self.git("worktree", "add", "-q", "--detach", str(other), "main")
        for attributes, tip, proved in (("merge=union", "work", False), ("binary", work, True)):
            self.write(".gitattributes", f"text {attributes}\n")
            for checkout in (self.repository, other):
                with self.subTest(attributes=attributes, checkout=checkout.name):
                    self.assertEqual(equal_changes.on_main(checkout, tip, "main"), proved)

    def test_a_folder_rename_conflict_gives_no_proof(self) -> None:
        # With directory renames, Git reports a conflict in the merge and prints no line for it in the diff.
        self.write("old/one", "one\n" * 9)
        _ = self.commit("Add a folder")
        _ = self.git("branch", "-q", "-f", "main", "work")
        _ = self.git("switch", "-q", "main")
        _ = self.git("mv", "old", "renamed")
        _ = self.commit("Rename the folder")
        _ = self.git("switch", "-q", "work")
        self.write("old/two", "two\n")
        work = self.commit("Add a file to the folder")
        _ = self.git("merge", "-q", "main", status=1)
        _ = self.commit("Merge main")
        self.assertTrue((self.repository / "renamed/two").exists())
        _ = self.git("switch", "-q", "main")
        _ = self.git("-c", "merge.directoryRenames=false", "cherry-pick", work)
        _ = self.git("switch", "-q", "work")
        self.assertFalse(self.on_main())

    def test_a_merge_of_three_parents_gives_no_proof(self) -> None:
        for name in ("one", "two"):
            _ = self.git("switch", "-q", "-c", name, "main")
            self.write(name, name)
            _ = self.commit(f"Add {name}")
        self.change_main("other", "other work\n")
        self.write("three", "three")
        _ = self.commit("Add three")
        _ = self.git("merge", "-q", "--no-edit", "main", "one", "two")
        for name in ("one", "two", "three"):
            self.change_main(name, name)
        self.assertEqual(len(self.git("rev-list", "--parents", "-n", "1", "work").split()), 5)
        with mock.patch.object(equal_changes, "_are_clean_merges", return_value=True):
            self.assertFalse(self.on_main())

    def test_a_repository_that_can_change_the_comparison_gives_no_proof(self) -> None:
        self.pick(*self.change_all_kinds())
        for name, value in (("diff.hidden.textconv", "true"), ("diff.external", "true"), ("merge.keep.driver", "true"),
                            ("diff.context", "0")):
            with self.subTest(name=name):
                _ = self.git("config", name, value)
                self.assertFalse(self.on_main())
                _ = self.git("config", "--unset", name)
                self.assertTrue(self.on_main())
        (self.repository / ".git/info").mkdir(exist_ok=True)
        root = self.git("rev-list", "--max-parents=0", "main")
        for name, content, proved in (("shallow", f"{root}\n", False), ("info/grafts", "", False),
                                      ("info/attributes", "text merge=union\n", False), ("info/attributes", "", True)):
            with self.subTest(name=name, content=content):
                path = self.repository / ".git" / name
                _ = path.write_text(content)
                self.assertEqual(self.on_main(), proved)
                path.unlink()
                self.assertTrue(self.on_main())

    def test_the_settings_of_the_machine_and_replaced_commits_do_not_change_the_result(self) -> None:
        commits = self.change_all_kinds()
        machine = Path(self.environment["GIT_CONFIG_GLOBAL"])
        _ = machine.write_text(machine.read_text() + "[diff]\n\tignoreSubmodules = all\n\tcontext = 0\n\texternal = true\n")
        with mock.patch.dict(os.environ, self.environment):
            self.pick(*commits[:-1])
            _ = self.git("replace", commits[-1], commits[-2])
            self.assertFalse(self.on_main())
            _ = self.git("replace", "-d", commits[-1])
            _ = self.git("switch", "-q", "main")
            _ = self.git("cherry-pick", commits[-1])
            self.assertTrue(self.on_main())

    def test_a_git_error_or_the_time_limit_gives_no_proof(self) -> None:
        self.pick(*self.change_all_kinds())
        self.assertFalse(equal_changes.on_main(self.repository, "absent", "main"))
        self.assertFalse(equal_changes.on_main(self.repository / "absent", "work", "main"))
        with mock.patch.object(equal_changes, "repository_git_timeout", return_value=0):
            self.assertFalse(self.on_main())
        blob = self.git("rev-parse", "main~1:binary")
        self.assertTrue(self.on_main())
        (self.repository / ".git/objects" / blob[:2] / blob[2:]).unlink()
        self.assertFalse(self.on_main())


if __name__ == "__main__":
    _ = unittest.main()
