"""Check Codex trust arguments with a private Git repository."""

import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch

from scripts.agents.codex_trust import trust_arguments
from scripts.lib import git_files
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

    def test_linked_worktree_of_a_bare_repository_trusts_only_the_folder(self) -> None:
        storage = self.root / "bare-storage"
        storage.mkdir()
        for name in ("bare.git", ".git"):
            with self.subTest(name=name):
                bare = storage / name
                self.git("clone", "-q", "--bare", str(self.main), str(bare))
                folder = self.root / f"worktree-{name}"
                self.git("-C", str(bare), "worktree", "add", "-q", "--detach", str(folder))

                self.assert_trust(folder, folder)

    def test_unreadable_git_config_trusts_only_the_launch_folder(self) -> None:
        config = self.main / ".git" / "config"
        config.unlink()
        config.mkdir()

        self.assert_trust(self.worktree, self.worktree)

    def test_linked_worktree_with_separate_git_storage_trusts_only_the_folder(self) -> None:
        separate = self.root / "separate-checkout"
        self.git("init", "-q", "--separate-git-dir", str(self.main / "separate.git"), str(separate))
        _ = commit_repository(separate, "Fixture", allow_empty=True, env=self.environment)
        folder = self.root / "separate-worktree"
        self.git("-C", str(separate), "worktree", "add", "-q", "--detach", str(folder))

        self.assert_trust(folder, folder)

    def test_permission_error_in_either_git_lookup_trusts_only_the_launch_folder(self) -> None:
        locate = git_files.locate
        for unreadable in (self.worktree, self.main):
            with self.subTest(unreadable=unreadable):
                def locate_readable(folder: Path, denied: Path = unreadable) -> git_files.Checkout:
                    if folder == denied:
                        raise PermissionError("fixture Git lookup denied")
                    return locate(folder)

                with patch.object(git_files, "locate", side_effect=locate_readable):
                    self.assert_trust(self.worktree, self.worktree)
