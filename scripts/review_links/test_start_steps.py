"""Test the measure of the server start."""
from __future__ import annotations

import os
import socket
import time
import unittest
from collections.abc import Mapping
from contextlib import nullcontext, redirect_stderr
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.review_links import serve
from scripts.review_links.start_steps import EXEC_NS, StartSteps

SECOND = 1_000_000_000
STARTED = 1_800_000_000 * SECOND


def line_after_two_steps(steps: StartSteps) -> str:
    """End one step 2.5 s after STARTED and the next one 0.25 s later."""
    with patch.object(time, "time_ns", side_effect=[STARTED + 5 * SECOND // 2, STARTED + 11 * SECOND // 4]):
        steps.end("imports")
        steps.end("socket")
    return steps.line()


class StartStepsTests(unittest.TestCase):
    def test_a_first_start_begins_at_the_start_time(self) -> None:
        with patch.dict(os.environ):
            _ = os.environ.pop(EXEC_NS, None)
            steps = StartSteps.begin(STARTED)
        self.assertEqual(line_after_two_steps(steps), "start: 2.75 s: imports 2.50, socket 0.25")

    def test_a_restart_begins_at_its_exec(self) -> None:
        environments: list[Mapping[str, str]] = []

        def refuse(_program: str, _arguments: list[str], environment: Mapping[str, str]) -> None:
            environments.append(environment)
            raise OSError("The new program cannot start.")

        with socket.socket() as listener:
            server = MagicMock(spec=serve.ReviewLinksServer)
            server.socket = listener
            server.studio_cache = SimpleNamespace(page_for_restart=nullcontext)
            with (patch.object(os, "execve", side_effect=refuse),
                  patch.object(time, "time_ns", return_value=STARTED - SECOND // 2),
                  redirect_stderr(StringIO()), self.assertRaisesRegex(OSError, "cannot start")):
                serve.restart(server)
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


if __name__ == "__main__":
    _ = unittest.main()
