"""Exercise the commands that manage an open AWS launch problem."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.aws_target import launch_problems, launch_watch
from scripts.aws_target.test_launch_watch import LaunchJournal, suite_refusal


class LaunchProblemsTests(unittest.TestCase):
    def test_clear_allows_a_new_notice_for_the_same_cause(self) -> None:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        journal.append(suite_refusal("merge-gate", 100))
        journal.watch()
        key, = journal.causes()
        initial_notice, = journal.notices

        for kind, item in (("bug", "L1705"), ("duplicate", "L100")):
            with self.subTest(kind=kind):
                self.assertEqual(launch_problems.main(["mark", key, "--" + kind, item]), 0)
                self.assertEqual(journal.causes()[key].get("mark"), {"kind": kind, "item": item})

        journal.append(suite_refusal("targeted-test", 110))
        journal.watch()
        self.assertEqual(journal.causes()[key].get("mark"), {"kind": "duplicate", "item": "L100"})
        journal.append(suite_refusal("targeted-test", 114), suite_refusal("targeted-test", 115))
        with patch("scripts.aws_target.launch_problems.time.time", return_value=115):
            self.assertEqual(launch_problems.main(["clear", key]), 0)
        journal.watch()
        self.assertEqual(journal.causes(), {})
        self.assertEqual(journal.notices, [initial_notice])

        path = journal.directory / launch_watch.JOURNAL
        _ = path.rename(path.with_suffix(".old"))
        journal.append(suite_refusal("merge-gate", 100), suite_refusal("targeted-test", 114))
        journal.watch()
        self.assertEqual(journal.causes(), {})
        self.assertEqual(journal.notices, [initial_notice])

        journal.append(suite_refusal("test-named", 120))
        journal.watch()
        first, second = journal.notices
        self.assertNotEqual(first.key, second.key)
        self.assertIn(key, second.text)
        self.assertEqual(journal.causes()[key]["count"], 1)
        self.assertEqual(journal.causes()[key]["first_at"], 120)
        self.assertNotIn("mark", journal.causes()[key])
