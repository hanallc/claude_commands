"""Check the branch tip read results."""
from __future__ import annotations

import subprocess
import unittest

from scripts.lib import merged_branch


class BranchTipTests(unittest.TestCase):
    def test_each_source_distinguishes_present_absent_and_unreadable(self) -> None:
        commit = "a" * 40
        ref = "refs/heads/work"
        present = merged_branch.PresentTip(commit)
        absent = merged_branch.AbsentTip()
        for local_code, origin_code, local, origin in (
            (0, 2, present, absent),
            (2, 0, absent, present),
            (1, 0, merged_branch.UnreadableTip("local read failed"), present),
            (0, 128, present, merged_branch.UnreadableTip("origin read failed")),
        ):
            with self.subTest(local=local_code, origin=origin_code):
                def run(*args: str) -> subprocess.CompletedProcess[str]:
                    match args[0]:
                        case "check-ref-format":
                            return subprocess.CompletedProcess(args, 0, "", "")
                        case "show-ref":
                            return subprocess.CompletedProcess(args, local_code, "", "local read failed")
                        case "rev-parse":
                            return subprocess.CompletedProcess(args, 0, commit + "\n", "")
                        case "ls-remote":
                            return subprocess.CompletedProcess(args, origin_code, f"{commit}\t{ref}\n", "origin read failed")
                        case "cat-file":
                            return subprocess.CompletedProcess(args, 0, "commit\n", "")
                        case _:
                            self.fail(f"unexpected Git command {args}")

                self.assertEqual(merged_branch.read_tips(run, "work"), merged_branch.BranchTips(local, origin))
