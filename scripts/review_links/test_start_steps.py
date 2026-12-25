"""Test the measure of the server start."""
from __future__ import annotations

import os
import socket
import tempfile
import time
import unittest
from collections.abc import Mapping
from contextlib import nullcontext, redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.production import delivery_store, list_records, staff, the_list
from scripts.review_links import review_page, serve
from scripts.review_links.start_steps import EXEC_NS, StartSteps, end_build_step, review_build_steps
from scripts.review_links.test_full_cleanup import timed_build

SECOND = 1_000_000_000
STARTED = 1_800_000_000 * SECOND


def line_after_two_steps(steps: StartSteps) -> str:
    """End one step 2.5 s after STARTED and the next one 0.25 s later."""
    with patch.object(time, "time_ns", side_effect=[STARTED + 5 * SECOND // 2, STARTED + 11 * SECOND // 4]):
        steps.end("imports")
        steps.end("socket")
    return steps.line()


def exec_environments(case: unittest.TestCase, listener: socket.socket) -> tuple[list[Mapping[str, str]], str]:
    """Restart a server whose new program cannot start. Give the environment of each exec and the journal."""
    environments: list[Mapping[str, str]] = []

    def refuse(_program: str, _arguments: list[str], environment: Mapping[str, str]) -> None:
        environments.append(environment)
        raise OSError("The new program cannot start.")

    server = MagicMock(spec=serve.ReviewLinksServer)
    server.socket = listener
    server.studio_cache = SimpleNamespace(page_for_restart=nullcontext)
    with (patch.object(os, "execve", side_effect=refuse), redirect_stderr(StringIO()) as journal,
          case.assertRaisesRegex(OSError, "cannot start")):
        serve.restart(server)
    return environments, journal.getvalue()


class SavedRowsTests(unittest.TestCase):
    def test_a_restart_saves_the_rows_and_continues_when_a_write_fails(self) -> None:
        for fault in (False, True):
            with (self.subTest(fault=fault), tempfile.TemporaryDirectory() as root, socket.socket() as listener,
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": f"{root}/state", "UNIT_HISTORY_DIR": f"{root}/history"})):
                keeper = staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22")
                list_records.folder(keeper).mkdir(parents=True)
                delivery_store.folder().mkdir(parents=True)
                self.assertEqual((the_list.after_links(keeper), delivery_store.records()), ({}, []))
                files = (Path(root, "state/counts/list-links.json"), Path(root, "history/delivery_records.json"))
                if fault:
                    for path in files:
                        path.mkdir(parents=True)
                environments, journal = exec_environments(self, listener)
                self.assertEqual(len(environments), 1)
                self.assertEqual([path.is_file() for path in files], [not fault] * 2)
                lines = [line for line in journal.splitlines() if "not saved" in line]
                self.assertEqual(len(lines), 2 if fault else 0, journal)
                self.assertNotIn("Traceback", journal)


class StartStepsTests(unittest.TestCase):
    def test_a_first_start_begins_at_the_start_time(self) -> None:
        with patch.dict(os.environ):
            _ = os.environ.pop(EXEC_NS, None)
            steps = StartSteps.begin(STARTED)
        self.assertEqual(line_after_two_steps(steps), "start: 2.75 s: imports 2.50, socket 0.25")

    def test_a_restart_begins_at_its_exec(self) -> None:
        with socket.socket() as listener, patch.object(time, "time_ns", return_value=STARTED - SECOND // 2):
            environments, _ = exec_environments(self, listener)
        with patch.dict(os.environ, {EXEC_NS: environments[0][EXEC_NS]}):
            steps = StartSteps.begin(STARTED)
            self.assertNotIn(EXEC_NS, os.environ)
        self.assertEqual(line_after_two_steps(steps), "start: 3.25 s: Python 0.50, imports 2.50, socket 0.25")

    def test_a_bad_exec_time_counts_as_a_first_start(self) -> None:
        for passed in ("", "soon", "-1", str(STARTED + 1)):
            with (self.subTest(passed=passed), patch.dict(os.environ, {EXEC_NS: passed}),
                  redirect_stderr(StringIO()) as errors):
                steps = StartSteps.begin(STARTED)
                self.assertNotIn(EXEC_NS, os.environ)
                self.assertEqual(line_after_two_steps(steps), "start: 2.75 s: imports 2.50, socket 0.25")
                self.assertIn("start time of the restart", errors.getvalue())


class BuildStepsTests(unittest.TestCase):
    def test_only_the_first_complete_build_has_steps_and_a_failure_leaves_none(self) -> None:
        lines: list[str] = []
        measured: list[bool] = []
        cache = MagicMock(_builds=0, _idle_build=False, report=lines.append)
        run = timed_build(vars(review_page.ReviewSnapshotCache))

        def build() -> None:
            measured.append(review_build_steps.get() is not None)
            end_build_step("actions")

        def fail() -> None:
            build()
            raise OSError("The build stops here.")

        with self.assertRaisesRegex(OSError, "stops here"):
            _ = run(cache, "asked", fail)
        self.assertIsNone(review_build_steps.get())
        self.assertEqual(lines, [])
        for _ in range(2):
            _ = run(cache, "asked", build)
            self.assertIsNone(review_build_steps.get())
        self.assertEqual(measured, [True, True, False])
        self.assertRegex(lines[0], r"^Review build 1: .* \(asked\): actions \d+\.\d\d, clean-up \d+\.\d\d$")
        self.assertRegex(lines[1], r"^Review build 2: .* \(asked\)$")


if __name__ == "__main__":
    _ = unittest.main()
