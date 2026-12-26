"""Set up gate suite tests with a shared tool runtime."""
from __future__ import annotations

import os
from typing import cast, override
from unittest import mock

from scripts.lib.git_test_support import fixture_git_environment
from scripts.production.gate_suites_test_support import GateSuitesFixture


class MergeGateSuitesFixture(GateSuitesFixture):
    @override
    def setUp(self) -> None:
        environment = {**fixture_git_environment(self.fixture_root.parent), "GIT_CONFIG_SYSTEM": os.devnull}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        super().setUp()
