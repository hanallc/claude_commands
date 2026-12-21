"""Shared fixtures for merge checkpoint tests."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import override
from scripts.worktree import worktrees
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, configure_test_environment


def setUpModule() -> None:
    state = Path(tempfile.mkdtemp(prefix="checkpoint-zone-fixture-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, state)
    environment = fixture_git_environment(state)
    _ = environment.pop("BASH_ENV", None)
    environment["ZONE_STATE"] = str(state)
    unittest.enterModuleContext(mock.patch.dict(os.environ, environment, clear=True))
    configure_test_environment()


class CheckpointMergeFixture(MergeCheckpointFixture):
    @override
    def bind_fixture(self, root: Path) -> None:
        super().bind_fixture(root)
        for key in tuple(self.env):
            if key.startswith("GIT_"):
                del self.env[key]
        self.env.update({key: value for key, value in fixture_git_environment(root.parent).items()
                         if key.startswith("GIT_")})
        self.env["GIT_CONFIG_SYSTEM"] = os.devnull

    def record_cleanup_branch(self, branch: str, *, tree: Path | None = None) -> None:
        workspace = self.root / "workspace"
        _ = write_config_fixture(self.root / "build_folders.conf", f"roots.workspace={workspace}\n")
        self.env["WORKTREES_STATE_DIR"] = str(self.root / "worktree-records")
        tree = tree if tree is not None else workspace / "origin" / "alpha" / "p2"
        base = self.git("rev-parse", "refs/heads/production")
        with mock.patch.dict(os.environ, self.env):
            worktrees.write_record(worktrees.new_record(tree, branch, self.checkout, base, "alpha", ""))
