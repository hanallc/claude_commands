"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from typing import final
import sys
import unittest

from scripts.production.checkpoint_run_test_support import FastTrackFixture
from scripts.production.cli_fixture import process_boundary
from scripts.production.test_fast_track_limits import expire_gate_wait_when_ready


@final
class FastTrackTests(FastTrackFixture):
    @unittest.skipUnless(sys.platform == "linux", "Gate recovery requires Linux")
    @process_boundary
    def test_check_time_limit_recovers_a_module_group_when_the_gate_stalls(self) -> None:
        _ = self.env.setdefault("CLAUDE_SESSION_NAME", "fast-track-fixture")
        expire_gate_wait_when_ready(self.control, "gate-group.pid", "module-group.pid")
        self.assert_stalled_gate_recovers(self.env["GATE_STATE_DIR"])
        self.assertLessEqual(float((self.control / "gate-timeout").read_text()), 20)


if __name__ == "__main__":
    _ = unittest.main()
