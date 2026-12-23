"""Check the workflow scan with fixed dates."""
from __future__ import annotations

import unittest
from datetime import date, timedelta

from scripts.production.scan_days import DayResult, ScanEnd, clean_days, decide, with_result


START = date(2026, 12, 1)


class ScanDaysTests(unittest.TestCase):
    def test_repeat_scans_share_one_day(self) -> None:
        for first, second, clean in ((0, 0, 1), (1, 0, 0), (0, 1, 0)):
            with self.subTest(first=first, second=second):
                days = with_result((DayResult(START, first),), DayResult(START, second))
                self.assertEqual(len(days), 1)
                self.assertEqual(clean_days(days), clean)

    def test_finding_resets_the_count_and_a_missed_day_preserves_it(self) -> None:
        days = (
            DayResult(START, 0),
            DayResult(date(2026, 12, 2), 1),
            DayResult(date(2026, 12, 3), 0),
            DayResult(date(2026, 12, 5), 0),
        )
        self.assertEqual(clean_days(days), 2)

    def test_end_and_question(self) -> None:
        days = tuple(DayResult(START + timedelta(days=offset), 0) for offset in range(14))
        for count, elapsed, asked, expected in (
            (13, 29, False, ScanEnd.CONTINUE),
            (13, 30, False, ScanEnd.ASK),
            (13, 31, True, ScanEnd.CONTINUE),
            (14, 13, False, ScanEnd.REMOVE),
            (14, 30, False, ScanEnd.REMOVE),
            (14, 32, True, ScanEnd.REMOVE),
        ):
            with self.subTest(count=count, elapsed=elapsed, asked=asked):
                result = decide(days[:count], started=START, today=START + timedelta(days=elapsed),
                                clean_limit=14, ask_after=30, asked=asked)
                self.assertIs(result, expected)
