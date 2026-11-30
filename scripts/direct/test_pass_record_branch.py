"""The branch read of a pass record runs git once for a folder outside any repository."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.direct import pass_record


class WorktreeBranchTests(unittest.TestCase):
    def test_a_folder_outside_a_repository_runs_git_once_until_a_repository_appears(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "outside"
            folder.mkdir()
            outside = subprocess.run(["git", "-C", str(folder), "rev-parse"], capture_output=True, check=False)
            self.assertNotEqual(outside.returncode, 0, "the temporary folder must be outside any repository")
            with patch.object(subprocess, "run", wraps=subprocess.run) as run:
                self.assertEqual(pass_record._worktree_branch(folder), "")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(pass_record._worktree_branch(folder), "")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(run.call_count, 1)
                _ = subprocess.run(["git", "init", "--quiet", "-b", "fixture-branch", str(folder)], check=True)
                self.assertEqual(pass_record._worktree_branch(folder), "fixture-branch")  # pyright: ignore[reportPrivateUsage]

    def test_a_folder_with_a_git_marker_that_git_refuses_runs_git_on_each_read(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "half-made"
            folder.mkdir()
            _ = (folder / ".git").write_text("gitdir: ../not-there-yet\n")
            with patch.object(subprocess, "run", wraps=subprocess.run) as run:
                self.assertEqual(pass_record._worktree_branch(folder), "")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(pass_record._worktree_branch(folder), "")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(run.call_count, 2)

    def test_a_missing_folder_reads_again_after_it_becomes_a_repository(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "later"
            self.assertEqual(pass_record._worktree_branch(folder), "")  # pyright: ignore[reportPrivateUsage]
            _ = subprocess.run(["git", "init", "--quiet", "-b", "made-later", str(folder)], check=True)
            self.assertEqual(pass_record._worktree_branch(folder), "made-later")  # pyright: ignore[reportPrivateUsage]


if __name__ == "__main__":
    _ = unittest.main()
