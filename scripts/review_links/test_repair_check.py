"""Test when a background index repair runs."""

from __future__ import annotations

import tempfile
import time
import unittest
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.production import record_store
from scripts.review_links import studio_cache
from scripts.review_links.repair_check import RepairCheck


class RepairCheckTests(unittest.TestCase):
    folder: Path = Path()
    check: RepairCheck = RepairCheck(tuple)

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "records"
        self.folder.mkdir()
        self.check = RepairCheck(partial(record_store.file_stamp, self.folder))

    def test_a_repair_is_due_at_the_start_and_after_a_folder_change(self) -> None:
        self.assertTrue(self.check.due())
        self.check.run(lambda: True)
        self.assertFalse(self.check.due())
        (self.folder / "answer").touch()
        self.assertTrue(self.check.due())

    def test_a_change_during_a_repair_makes_the_next_repair_due(self) -> None:
        def repair() -> bool:
            (self.folder / "answer").touch()
            return True

        self.check.run(repair)
        self.assertTrue(self.check.due())
        self.check.run(lambda: True)
        self.assertFalse(self.check.due())

    def test_a_repair_with_work_left_or_an_error_stays_due(self) -> None:
        self.check.run(lambda: True)
        self.check.run(lambda: False)
        self.assertTrue(self.check.due())
        self.check.run(lambda: True)
        with self.assertRaises(RuntimeError):
            self.check.run(self.fail_with(RuntimeError("The repair stopped.")))
        self.assertTrue(self.check.due())

    def test_an_unreadable_folder_keeps_its_repair_due(self) -> None:
        check = RepairCheck(self.fail_with(PermissionError(self.folder)))
        check.run(lambda: True)
        self.assertTrue(check.due())

    def test_a_full_check_is_due_after_the_configured_interval(self) -> None:
        with patch.object(time, "monotonic", return_value=100.0) as clock:
            self.check.run(lambda: True)
            clock.return_value = 99.0 + studio_cache.idle_build_seconds()
            self.assertFalse(self.check.due())
            clock.return_value += 1
            self.assertTrue(self.check.due())

    @staticmethod
    def fail_with(error: Exception) -> Callable[[], bool]:
        def fail() -> bool:
            raise error

        return fail
