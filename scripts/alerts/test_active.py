"""Test the active alert records that the Alerts page reads."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import active

ALERT = active.ActiveAlert("Spend reached the limit.", 100.0, "New work drains.", "Drain the target.", "builds",
                           "The day ends.", until=200.0)


class ActiveTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="alerts-active-test-")))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)})))

    def test_a_record_is_active_until_its_end_time_or_its_clear(self) -> None:
        active.record(21, ALERT)
        self.assertEqual(active.active(150.0), {21: ALERT})
        self.assertEqual(active.active(200.0), {})
        active.record(21, ALERT)
        active.clear(21)
        active.clear(21)
        self.assertEqual(active.active(150.0), {})

    def test_a_record_without_an_end_time_stays_until_its_clear(self) -> None:
        kept = active.ActiveAlert("Down.", 1.0, "Wait.", "Machine down.", "nate", "The machine answers.")
        active.record(1, kept)
        self.assertEqual(active.active(1e12), {1: kept})

    def test_an_unreadable_record_does_not_count(self) -> None:
        active.record(21, ALERT)
        _ = (active.folder() / "22.json").write_text("{", encoding="utf-8")
        _ = (active.folder() / "notes.json").write_text("{}", encoding="utf-8")
        self.assertEqual(active.active(150.0), {21: ALERT})


if __name__ == "__main__":
    _ = unittest.main()
