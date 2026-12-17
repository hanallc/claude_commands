"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from typing import final
import sys
import unittest

from scripts.production.checkpoint_run_test_support import FastTrackFixture
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    @unittest.skipUnless(sys.platform == "linux", "Gate recovery requires Linux")
    @process_boundary
    def test_check_time_limit_recovers_a_module_group_when_the_gate_stalls(self) -> None:
        self.assert_stalled_gate_recovers(self.env["GATE_STATE_DIR"])


if __name__ == "__main__":
    _ = unittest.main()
