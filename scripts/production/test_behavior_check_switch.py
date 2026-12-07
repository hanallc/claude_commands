"""Check the behavior review switch with private configuration."""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast
import unittest
from unittest import mock

from scripts.lib import conf_reads
from scripts.production import behavior_check


class BehaviorCheckSwitchTests(unittest.TestCase):
    def configure(self, value: Literal["true", "false"]) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        _ = (directory / "behavior_check.conf").write_text(
            f"# one of: true, false\nenabled = {value}\n", encoding="utf-8")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, CONF_DIR=str(directory))))

    def test_disabled_check_skips_git(self) -> None:
        self.configure("false")
        with mock.patch.object(behavior_check.GitRange, "git") as git:
            behavior_check.require_review(behavior_check.GitRange(Path("unused"), "base", "tip"))
            self.assertEqual(behavior_check.main(["check", "--repo", "unused", "--base", "base", "--commit", "tip"]), 0)
        git.assert_not_called()

    def test_disabled_run_prints_one_line_and_starts_no_review(self) -> None:
        self.configure("false")
        tests = behavior_check.ChangedTests((behavior_check.TestChange("test_fixture.py::test_move", "old", "new"),),
                                            "origin", ())
        with (mock.patch.object(behavior_check, "import_module") as review,
              mock.patch.object(behavior_check.GitRange, "comparison_range", return_value=None),
              mock.patch.object(behavior_check, "changed_tests", return_value=tests),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(behavior_check.main(["run", "--repo", "unused", "--base", "base", "--commit", "tip"]), 0)
        review.assert_not_called()
        self.assertEqual(output.getvalue(), "behavior_check: the check is off (config/behavior_check.conf enabled = false)\n")

    def test_enabled_check_refuses_a_changed_test_without_a_record(self) -> None:
        self.configure("true")
        change = behavior_check.GitRange(Path("unused"), "base", "tip")
        tests = behavior_check.ChangedTests((behavior_check.TestChange("test_fixture.py::test_move", "old", "new"),),
                                            "origin", ())
        with (mock.patch.object(behavior_check, "changed_tests", return_value=tests) as changed,
              mock.patch.object(behavior_check, "read_record", return_value=behavior_check.NoReview.MISSING),
              self.assertRaisesRegex(behavior_check.BehaviorCheckError, "no review is on record")):
            behavior_check.require_review(change)
        changed.assert_called_once_with(change, timeout=None)

    def test_a_fixture_without_the_file_uses_the_repository_switch(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, CONF_DIR=str(directory))))
        # The gate shifts fixture reads to the test defaults; this test reads the repository file.
        _ = self.enterContext(mock.patch.object(conf_reads, "shift_reads_enabled", return_value=False))
        repository = Path(behavior_check.__file__).resolve().parents[2] / "config" / "behavior_check.conf"
        self.assertEqual(behavior_check.enabled(), "enabled = true" in repository.read_text(encoding="utf-8"))
