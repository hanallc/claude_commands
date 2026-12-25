"""Test the log line of a slow List item."""
from __future__ import annotations

import os
import unittest
from contextlib import redirect_stderr
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.review_links import item_details
from scripts.review_links.item_details import DetailSource, DetailSteps


class DetailStepsTests(unittest.TestCase):
    def slow_line(self, request_started: float, now: float, source: DetailSource, steps: DetailSteps | None) -> str:
        with (patch.object(item_details, "time", SimpleNamespace(monotonic=lambda: now)),
              patch.object(os, "getloadavg", return_value=(107.6, 1.0, 1.0)), redirect_stderr(StringIO()) as errors):
            item_details.report_slow("keeper/L1", request_started, source, steps)
        return errors.getvalue()

    def test_the_line_gives_each_step_and_also_shows_a_slow_read_that_a_short_request_continues(self) -> None:
        clocks = SimpleNamespace(monotonic=MagicMock(side_effect=[10.0, 12.0, 15.0, 15.5]),
                                 thread_time=MagicMock(side_effect=[1.0, 1.5, 1.75, 1.75]),
                                 process_time=MagicMock(side_effect=[4.0, 6.0, 8.0, 9.0]))
        with patch.object(item_details, "time", clocks):
            with item_details.measured_read() as steps:
                item_details.end_step("links")
                item_details.end_step("plan")
            item_details.end_step("not measured")
        parts = "links 2.00 (CPU 0.50), plan 3.00 (CPU 0.25), release 0.50 (CPU 0.00); CPU of the other threads 4.25"
        self.assertEqual(self.slow_line(9.0, 15.75, DetailSource.DISK, steps),
                         "review-links Studio detail keeper/L1: 6.8 s, disk, load 108: before the read 1.00, "
                         + f"{parts}; after the read 0.25\n")
        self.assertEqual(self.slow_line(15.0, 15.75, DetailSource.DISK, steps),
                         "review-links Studio detail keeper/L1: 0.8 s, disk, load 108: before the read 0.00, "
                         + f"{parts}; after the read 0.25\n")

    def test_the_cpu_time_of_the_other_threads_is_never_below_zero(self) -> None:
        clocks = SimpleNamespace(monotonic=lambda: 1.0, thread_time=MagicMock(side_effect=[1.0, 1.002]), process_time=lambda: 1.0)
        with patch.object(item_details, "time", clocks), item_details.measured_read() as steps:
            pass
        self.assertEqual(steps.parts(), "release 0.00 (CPU 0.00); CPU of the other threads 0.00")

    def test_a_line_without_a_read_has_no_steps_and_a_fast_request_has_no_line(self) -> None:
        self.assertEqual(self.slow_line(10.0, 12.0, DetailSource.STILL_READING, None),
                         "review-links Studio detail keeper/L1: 2.0 s, still reading, load 108\n")
        self.assertEqual(self.slow_line(10.0, 11.0, DetailSource.KEPT_COPY, None), "")


if __name__ == "__main__":
    _ = unittest.main()
