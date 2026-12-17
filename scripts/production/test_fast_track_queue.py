"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from pathlib import Path
from typing import final
import threading
import time
import unittest

from scripts.production.checkpoint_run_test_support import FastTrackFixture, MODULE
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    @process_boundary
    def test_red_queued_gate_prevents_the_push_and_allows_a_clean_retry(self) -> None:
        self.write(self.unit, "scripts/sample/item.py", MODULE.replace('VALUE = "before"', 'VALUE = "incorrect"'))
        red_test = self.fast_track()
        self.assert_refused(red_test, "gate.py --tests-only --module sample/test_item.py --module sample/test_item_extra.py")
        self.assertIn("AssertionError: 'incorrect' != 'after'", red_test.stdout)
        gate_run, = self.observations("gate")
        self.assertEqual(gate_run["target"], "claude-aws")
        self.assertEqual(list((self.records_dir / "attempts").glob("*.json")), [])
        self.assertIn('VALUE = "incorrect"', (self.unit / "scripts/sample/item.py").read_text())
        self.change_module()
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)

    @process_boundary
    def test_fast_track_gate_verifies_its_placement_owner_job(self) -> None:
        self.change_module()
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run, = self.observations("gate")
        self.assertEqual(run["modules"], ["sample/test_item.py", "sample/test_item_extra.py"])

    @process_boundary
    def test_queue_refusal_reports_one_line_and_prevents_publication(self) -> None:
        self.change_module()
        reason = "No eligible gate target.\nThe queue is closed."
        _ = (self.control / "refuse-placement").write_text(reason)
        result = self.fast_track()
        self.assert_refused(result)
        self.assertEqual(result.stderr, "fast-track: No eligible gate target. The queue is closed.\n")

    @process_boundary
    def test_the_queue_wait_does_not_count_in_the_check_limit(self) -> None:
        # List 3065: only the gate run counts in the limit.
        limit = 8
        self.settings["check_time_limit_seconds"] = limit
        self.save_config()
        hold = self.control / "hold-placement"
        hold.touch()
        waiting = self.control / "waiting-episode"

        def release() -> None:
            while not waiting.exists():
                time.sleep(0.05)
            time.sleep(limit + 1)
            hold.unlink()

        releaser = threading.Thread(target=release, daemon=True)
        releaser.start()
        self.change_module()
        result = self.fast_track()
        releaser.join(timeout=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.control / "cancelled-episode").exists())
        run, = self.observations("gate")
        self.assertEqual(run["modules"], ["sample/test_item.py", "sample/test_item_extra.py"])

    @process_boundary
    def test_check_limit_stops_test_modules_without_imports(self) -> None:
        self.settings["check_time_limit_seconds"] = 20
        self.save_config()
        path = "scripts/sample/retired.py"
        (self.unit / path).unlink()
        result = self.fast_track(path)
        self.assert_refused(result, "over the fast-track time limit; use the normal path")
        run, = self.observations("gate")
        self.assertEqual(run["modules"], ["sample/test_retired.py"])
        self.assertEqual(run["imports"], [])
        self.assertTrue((self.control / "test-started").exists())
        self.assertEqual(self.build_folder_state(Path(str(run["cwd"]))), "free")


if __name__ == "__main__":
    _ = unittest.main()
