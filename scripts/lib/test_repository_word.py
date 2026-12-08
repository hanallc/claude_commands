"""Test repository names when Git stores metadata outside the checkout."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import override
from unittest import mock

from scripts.buildlog import repository
from scripts.lib import conf, removal_guard
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture


class SharedGitDirectoryTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {
            **fixture_git_environment(self.root), "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root),
            "CONF_DIR": str(self.root), "STAFF_FILE": str(self.root / "staff.json"),
        }, clear=True))
        git_environment = repository.checkout_git_environment
        _ = self.enterContext(mock.patch.object(repository, "checkout_git_environment",
                                               side_effect=lambda: {**git_environment(), "GIT_CONFIG_NOSYSTEM": "1"}))
        _ = write_config_fixture(self.root / "build_folders.conf", "repo_word.claude_commands=claude\n")
        _ = write_config_fixture(self.root / "copies.conf", "git_timeout_seconds=5\n")
        self.git(self.root, "init", "-q")
        self.git(self.root, "remote", "add", "origin", "https://example.invalid/other.git")
        self.git(self.root, "commit", "-q", "--allow-empty", "-m", "Create the fixture")

    def git(self, directory: Path, *args: str) -> None:
        _ = subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, timeout=5)

    def assert_staff_checkout_gives_no_removal_name(self, worktree: Path) -> None:
        showrunner = "33333333-3333-4333-8333-333333333333"
        rows = [
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "claude"},
            {"id": "22222222-2222-4222-8222-222222222222", "parent": showrunner,
             "kind": "unit", "name": "resources", "unit_type": "direct",
             "worktree": {"machine": conf.local_host_key_name(), "path": str(worktree), "state": "present"}},
        ]
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 2, "rows": rows}), encoding="utf-8")
        self.assertEqual(repository.word_from_checkout(worktree), "claude")
        self.assertEqual(removal_guard.known_names().repositories, frozenset())

    def test_linked_worktree_of_bare_repository_uses_the_shared_origin(self) -> None:
        bare = self.root / "bare.git"
        worktree = self.root / "linked"
        self.git(self.root, "clone", "-q", "--bare", ".", str(bare))
        self.git(bare, "remote", "set-url", "origin", "https://example.invalid/claude_commands.git")
        self.git(bare, "worktree", "add", "-q", "--detach", str(worktree))
        self.assert_staff_checkout_gives_no_removal_name(worktree)

    def test_checkout_with_separate_git_directory_uses_its_origin(self) -> None:
        worktree = self.root / "separate"
        self.git(self.root, "init", "-q", "--separate-git-dir", str(self.root / "metadata"), str(worktree))
        self.git(worktree, "remote", "add", "origin", "https://example.invalid/claude_commands.git")
        self.assert_staff_checkout_gives_no_removal_name(worktree)
