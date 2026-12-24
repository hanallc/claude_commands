"""Exercise the commands that manage an open AWS launch problem."""
from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import active
from scripts.aws_target import launch_problems, launch_watch
from scripts.aws_target.test_launch_watch import NOTICE_HOLDER, LaunchJournal, suite_refusal
from scripts.lib.file_lock import exclusive
from scripts.production import staff


class LaunchProblemsTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((NOTICE_HOLDER,))))

    def test_clear_drops_a_queued_notice_before_send(self) -> None:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        journal.append(suite_refusal("merge-gate", 100),
                       {"time": 101, "result": "refused", "error_code": "AuthFailure"})

        with exclusive(journal.directory / launch_watch.SEND_LOCK):
            journal.watch()
        self.assertEqual(len(active.active()[70].notice.splitlines()), 2)
        key, = (key for key, cause in journal.causes().items() if cause["error_code"] == "AuthFailure")
        self.assertIn("pending_notice", journal.causes()[key])
        self.assertEqual(launch_problems.main(["clear", key[:8]]), 0)
        self.assertEqual(len(active.active()[70].notice.splitlines()), 1)
        self.assertNotIn(key[:8], active.active()[70].notice)
        self.assertEqual(journal.notices, [])
        journal.watch()
        notice, = journal.notices
        self.assertIn("SuiteMode", notice.text)
        cause, = journal.causes().values()
        self.assertNotIn("pending_notice", cause)

    def test_ambiguous_prefix_changes_nothing(self) -> None:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        journal.append(suite_refusal("merge-gate", 100))
        journal.watch()
        state = launch_watch.read_state(journal.directory)
        key, = state["causes"]
        state["causes"][key[:8] + "a" * 56] = state["causes"][key]
        launch_watch.save_state(journal.directory, state)
        for command in (["clear", key[:8]], ["mark", key[:8], "--bug", "L1"]):
            with self.subTest(command=command), redirect_stderr(StringIO()) as errors:
                self.assertEqual(launch_problems.main(command), 1)
                self.assertIn("more than one cause", errors.getvalue())
                self.assertEqual(journal.causes(), state["causes"])

    def test_clear_allows_a_new_notice_for_the_same_cause(self) -> None:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        journal.append(suite_refusal("merge-gate", 100))
        journal.watch()
        key, = journal.causes()
        first, = journal.notices

        for kind, item in (("bug", "L1705"), ("duplicate", "L100")):
            with self.subTest(kind=kind):
                self.assertEqual(launch_problems.main(["mark", key[:8] if kind == "bug" else key, "--" + kind, item]), 0)
                self.assertEqual(journal.causes()[key].get("mark"), {"kind": kind, "item": item})

        journal.append(suite_refusal("targeted-test", 110))
        journal.watch()
        self.assertEqual(journal.causes()[key].get("mark"), {"kind": "duplicate", "item": "L100"})
        journal.append(suite_refusal("targeted-test", 114), suite_refusal("targeted-test", 115))
        with patch("scripts.aws_target.launch_problems.time.time", return_value=115):
            self.assertEqual(launch_problems.main(["clear", key]), 0)
        self.assertNotIn(70, active.active())
        journal.watch()
        self.assertEqual(journal.causes(), {})
        self.assertEqual(journal.notices, [first])

        path = journal.directory / launch_watch.JOURNAL
        _ = path.rename(path.with_suffix(".old"))
        journal.append(suite_refusal("merge-gate", 100), suite_refusal("targeted-test", 114))
        journal.watch()
        self.assertEqual(journal.causes(), {})
        self.assertEqual(journal.notices, [first])

        journal.append(suite_refusal("test-named", 120))
        journal.watch()
        original, again = journal.notices
        self.assertEqual(original, first)
        self.assertEqual(again.text, first.text)
        self.assertNotEqual(again.key, first.key)
        self.assertEqual(journal.causes()[key]["count"], 1)
        self.assertEqual(journal.causes()[key]["first_at"], 120)
        self.assertNotIn("mark", journal.causes()[key])
