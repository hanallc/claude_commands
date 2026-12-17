"""Set up gate suite tests with a shared tool runtime."""
from __future__ import annotations

import os
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.copies.copies_test_support import copy_fixture_snapshot
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.checkout_test_support import copy_runtime
from scripts.production.gate_test_support import seal_runtime
from scripts.production.gate_suites_test_support import GateSuitesFixture


class MergeGateSuitesFixture(GateSuitesFixture):
    @override
    def install_tool_runtime(self) -> None:
        shared = self.fixture_snapshot / "runtime"
        if not shared.is_dir():
            copy_runtime(shared / "tools")
            seal_runtime(shared)
        tools = self.bin.parent
        tools.mkdir()
        for folder in ("scripts", "config"):
            (tools / folder).symlink_to(shared / "tools" / folder, target_is_directory=True)

    @override
    def save_fixture_seed(self, snapshot: Path) -> None:
        copy_fixture_snapshot(self.fixture_root, snapshot)

    @override
    def setUp(self) -> None:
        environment = {**fixture_git_environment(self.fixture_root.parent), "GIT_CONFIG_SYSTEM": os.devnull}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        super().setUp()
