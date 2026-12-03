"""Check Codex trust arguments with a private Git repository."""

import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import cast, final, override

from scripts.agents.codex_trust import trust_arguments
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class CodexTrustTests(unittest.TestCase):
    root: Path = Path()
    main: Path = Path()
    worktree: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.main = self.root / 'Main "checkout"'
        self.worktree = self.root / "Worktree \\ café"
        self.environment = fixture_git_environment(self.root)
        self.git("init", "-q", str(self.main))
        _ = commit_repository(self.main, "Fixture", allow_empty=True, env=self.environment)
        self.git("-C", str(self.main), "worktree", "add", "-q", "--detach", str(self.worktree))

    def git(self, *arguments: str) -> None:
        _ = subprocess.run(["git", *arguments], env=self.environment, capture_output=True,
                           check=True, timeout=TEST_HANG_GUARD_SECS)

    def assert_trust(self, folder: Path, *trusted: Path) -> None:
        arguments = ["resume", "thread"]
        command = trust_arguments("codex", str(folder), arguments)
        self.assertEqual(command[:3], ["-C", str(folder), "-c"])
        self.assertEqual(command[4:], arguments)
        self.assertEqual(cast(object, tomllib.loads(command[3])),
                         {"projects": {str(path): {"trust_level": "trusted"} for path in trusted}})

    def test_worktree_launch_trusts_the_folder_and_main_checkout(self) -> None:
        nested = self.worktree / "project"
        nested.mkdir()
        for folder in (self.worktree, nested):
            with self.subTest(folder=folder):
                self.assert_trust(folder, folder, self.main)

    def test_main_checkout_launch_trusts_only_the_folder(self) -> None:
        nested = self.main / "project"
        nested.mkdir()
        for folder in (self.main, nested):
            with self.subTest(folder=folder):
                self.assert_trust(folder, folder)

    def test_launch_outside_git_trusts_only_the_folder(self) -> None:
        folder = self.root / "outside"
        folder.mkdir()
        self.assert_trust(folder, folder)
