"""Tests for the Kill route of a Mac run row."""
from __future__ import annotations

from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import cast, override
import unittest
from unittest.mock import patch

from scripts.build_queue import admission_records, mac_kill
from scripts.lib import process_start
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test import mac_queue_run

EPISODE = "0123456789abcdef0123456789abcdef"


def mac_step(*, episode: str = EPISODE, guest: bool = False) -> admission_records.RunningStep:
    return admission_records.RunningStep(
        "session", "verify", "test", "/work", 0, admission_records.RemoteMemoryUnavailable("remote"),
        pid=admission_records.PidNotRecorded(), mac_placement=f"{episode}/1",
        assignment_target="mac-linux" if guest else "")


def reservation(pid: int, start_time: str) -> admission_records.Reservation:
    return cast(admission_records.Reservation, cast(object, {"pid": pid, "start_time": start_time}))


class MacKillTests(unittest.TestCase):
    home: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))

    def start_run(self) -> tuple[ManagedProcess[bytes], mac_kill.MacQueueRun]:
        process = self.enterContext(launch(["sleep", str(TEST_HANG_GUARD_SECS)], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.addCleanup(process.kill)
        started = process_start.proc_table_start(process.pid, mac_kill.PROC)
        assert isinstance(started, process_start.Started)
        receipts = self.home / mac_queue_run.RECEIPTS
        receipts.mkdir(parents=True)
        _ = (receipts / (EPISODE + ".json")).write_text(json.dumps({"episode": EPISODE, "pid": process.pid}))
        run = self.home / mac_queue_run.RUNS / EPISODE
        run.mkdir(parents=True)
        (run / "lock").touch()
        route = mac_kill.mac_stop_route(mac_step(), reservation(process.pid, started.start))
        assert isinstance(route, mac_kill.MacQueueRun)
        return process, route

    def wait_state(self, route: mac_kill.MacQueueRun) -> object:
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while isinstance(state := mac_kill.mac_stop_state(route), mac_kill.MacStopping):
            if time.monotonic() > deadline:
                self.fail("The Mac stop did not finish.")
            time.sleep(0.01)
        return state

    def test_route_names_only_the_mac_run_its_receipt_confirms(self) -> None:
        process, route = self.start_run()
        self.assertEqual(route.episode, EPISODE)
        self.assertEqual(route.pid, process.pid)
        same = reservation(process.pid, route.start_time)
        self.assertEqual(mac_kill.mac_stop_route(mac_step(guest=True), same), mac_kill.NoMacStopRoute())
        self.assertEqual(mac_kill.mac_stop_route(mac_step(episode=""), same), mac_kill.NoMacStopRoute())
        reused = reservation(process.pid, str(int(route.start_time) + 1))
        self.assertEqual(mac_kill.mac_stop_route(mac_step(), reused), mac_kill.NoMacStopRoute())
        _ = (self.home / mac_queue_run.RECEIPTS / (EPISODE + ".json")).write_text(
            json.dumps({"episode": EPISODE, "pid": process.pid + 1}))
        self.assertEqual(mac_kill.mac_stop_route(mac_step(), same), mac_kill.NoMacStopRoute())

    def test_kill_ends_the_run_and_its_cleanup_removes_the_folder_and_receipt(self) -> None:
        process, route = self.start_run()
        self.assertEqual(mac_kill.mac_stop_state(route), mac_kill.MacStopping())
        self.assertEqual(mac_kill.send_mac_stop(route), mac_kill.Sent())
        self.assertEqual(process.wait(TEST_HANG_GUARD_SECS), -15)
        self.assertEqual(self.wait_state(route), mac_kill.MacStopped())
        self.assertFalse((self.home / mac_queue_run.RUNS / EPISODE).exists())
        self.assertFalse((self.home / mac_queue_run.RECEIPTS / (EPISODE + ".json")).exists())
        self.assertEqual(mac_kill.send_mac_stop(route), mac_kill.NoMacStopRoute())

    def test_a_failed_cleanup_reports_that_the_claim_stays(self) -> None:
        process, route = self.start_run()
        _ = mac_kill.send_mac_stop(route)
        _ = process.wait(TEST_HANG_GUARD_SECS)
        _ = (self.home / mac_queue_run.RUNS / EPISODE / "run.json").write_text(json.dumps({
            "lifecycle_script": str(self.home / "missing-callback"), "arguments": [], "host": "mac"}))
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.wait_state(route), mac_kill.MacClaimStays())
        self.assertIn("cleanup of an ended run failed", errors.getvalue())
        self.assertTrue((self.home / mac_queue_run.RUNS / EPISODE).is_dir())


if __name__ == "__main__":
    _ = unittest.main()
