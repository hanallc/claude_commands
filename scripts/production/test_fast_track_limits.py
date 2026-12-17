"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from pathlib import Path
from typing import final
import sys
import unittest

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.checkpoint_run_test_support import FastTrackFixture
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    @unittest.skipUnless(sys.platform == "linux", "Gate recovery requires Linux")
    @process_boundary
    def test_check_time_limit_recovers_a_gate_with_relative_state(self) -> None:
        self.assert_stalled_gate_recovers("gate-state")

    @unittest.skipUnless(sys.platform == "linux", "The exit check requires Linux")
    @process_boundary
    def test_check_limit_stops_a_running_import(self) -> None:
        self.settings["check_time_limit_seconds"] = 20
        self.save_config()
        pid_file = self.control / "import.pid"
        path = "scripts/sample/hang.py"
        self.write(self.unit, path, f"""import os
from pathlib import Path
import signal

signal.alarm({2 * TEST_HANG_GUARD_SECS})
Path({str(pid_file)!r}).write_text(str(os.getpid()))
signal.pause()
""")
        result = self.fast_track(path)
        self.assert_refused(result, "over the fast-track time limit; use the normal path")
        run, = self.observations("gate")
        self.assertEqual(run["modules"], [])
        self.assertEqual(run["imports"], [path])
        self.assert_check_process_exited(pid_file)
        self.assertEqual(self.build_folder_state(Path(str(run["cwd"]))), "free")


if __name__ == "__main__":
    _ = unittest.main()
