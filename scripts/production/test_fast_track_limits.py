"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import final
import sys
import time
import unittest
from unittest.mock import patch

from scripts.copies import copies
from scripts.lib.build_steps import FastTrackGateCommand
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import fast_track, land_runs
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



@final
class CheckLimitClockTests(unittest.TestCase):
    def test_the_queue_wait_does_not_count_in_the_check_limit(self) -> None:
        # List 3065: a fake clock moves past the limit during the queue wait; the gate wait still gets the full limit.
        limit = 120.0
        now = [1000.0]
        timeouts: list[float | None] = []

        class FinishedGate:
            def wait(self, timeout: float | None = None) -> int:
                timeouts.append(timeout)
                return 0

            def close(self) -> None:
                pass

        def run_copy(*_arguments: object, wait_for_gate: Callable[[FinishedGate, Path, Callable[[], None]], int],
                     **_options: object) -> int:
            now[0] += 10 * limit
            return wait_for_gate(FinishedGate(), Path("copy"), lambda: None)

        check = FastTrackGateCommand("source", "commit", "owner", str(limit), ("gate.py",))
        with (TemporaryDirectory() as state,
              patch.object(time, "monotonic", side_effect=lambda: now[0]),
              patch.object(copies, "run_copy", side_effect=run_copy),
              patch.object(copies, "term_ends_run", nullcontext),
              patch.object(land_runs, "state_dir", return_value=Path(state))):
            self.assertEqual(fast_track.run_check_gate(check, limit), 0)
        self.assertEqual(timeouts, [limit])


if __name__ == "__main__":
    _ = unittest.main()
