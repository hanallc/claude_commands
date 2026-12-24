"""A waiting caller ends after one TERM, and the stop states stay true (List 1010)."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from typing import cast
import unittest
from unittest.mock import patch

from scripts.build_queue import admission_records, waiting_stop
from scripts.build_queue.kill_action import NoStopRoute
from scripts.build_queue.queue_fixture import head_reading
from scripts.lib import limit_stops, process_start
from scripts.lint.memory_test_support import write_config_fixture

TERM_IGNORED = "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
WAITS = "import sys, time; print('ready', flush=True); time.sleep(60)"


class WaitingStopTests(unittest.TestCase):
    def start_caller(self, code: str) -> subprocess.Popen[str]:
        caller: subprocess.Popen[str] = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(caller.wait)
        self.addCleanup(caller.kill)
        assert caller.stdout is not None
        line = cast(str, caller.stdout.readline())
        self.assertEqual(line.strip(), "ready")
        return caller

    def reading_for(self, caller: subprocess.Popen[str], start_time: str) -> admission_records.QueueRead:
        reading = head_reading()
        step = replace(reading.view.waiting[0], pid=caller.pid)
        path, row = reading.ordered[0]
        return replace(reading, view=replace(reading.view, waiting=(step,)),
                       ordered=[(path, {**row, "pid": caller.pid, "start_time": start_time})])

    def started(self, caller: subprocess.Popen[str]) -> str:
        started = process_start.proc_table_start(caller.pid, Path("/proc"))
        assert isinstance(started, process_start.Started)
        return started.start

    def test_one_term_ends_the_waiting_caller_and_the_state_says_the_wait_ended(self) -> None:
        caller = self.start_caller(WAITS)
        reading = self.reading_for(caller, self.started(caller))
        route = waiting_stop.waiting_stop_route(reading, reading.view.waiting[0])
        assert isinstance(route, waiting_stop.WaitingCaller)
        self.assertEqual((route.pid, route.owner, route.kind), (caller.pid, "head-session", "memory_queue"))
        sent = waiting_stop.send_waiting_stop(route)
        assert isinstance(sent, waiting_stop.Sent)
        self.assertEqual(caller.wait(timeout=10), -signal.SIGTERM)
        self.assertEqual(waiting_stop.waiting_stop_state(route, sent), waiting_stop.WaitEnded())
        self.assertEqual(waiting_stop.send_waiting_stop(route), waiting_stop.WaitEnded())

    def test_a_caller_that_ignores_term_is_stopping_then_survived(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(root / "shutdown.conf", "stop_grace_seconds=2")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(root)})))
        caller = self.start_caller(TERM_IGNORED)
        reading = self.reading_for(caller, self.started(caller))
        route = waiting_stop.waiting_stop_route(reading, reading.view.waiting[0])
        assert isinstance(route, waiting_stop.WaitingCaller)
        sent = waiting_stop.send_waiting_stop(route)
        assert isinstance(sent, waiting_stop.Sent)
        with patch.object(limit_stops, "record") as limit_stop:
            self.assertEqual(waiting_stop.waiting_stop_state(route, sent, now=sent.at), waiting_stop.Stopping())
            limit_stop.assert_not_called()
            self.assertIsInstance(waiting_stop.waiting_stop_state(route, sent, now=sent.at + 300),
                                  waiting_stop.CallerSurvived)
        limit_stop.assert_called_once_with(
            limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), 2,
            f"waiting {route.kind} caller (pid {route.pid}) still ran after SIGTERM")
        self.assertIsNone(caller.poll())

    def test_a_reused_pid_gets_no_term(self) -> None:
        caller = self.start_caller(WAITS)
        stale = str(int(self.started(caller)) - 1)
        reading = self.reading_for(caller, stale)
        route = waiting_stop.waiting_stop_route(reading, reading.view.waiting[0])
        assert isinstance(route, waiting_stop.WaitingCaller)
        self.assertEqual(waiting_stop.send_waiting_stop(route), waiting_stop.WaitEnded())
        self.assertIsNone(caller.poll())

    def test_a_row_with_no_recorded_start_time_has_no_route(self) -> None:
        caller = self.start_caller(WAITS)
        reading = self.reading_for(caller, "")
        self.assertEqual(waiting_stop.waiting_stop_route(reading, reading.view.waiting[0]), NoStopRoute())


if __name__ == "__main__":
    _ = unittest.main()
