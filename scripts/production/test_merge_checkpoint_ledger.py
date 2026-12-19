"""Exercise checkpoint merges against disposable repositories and command stubs."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from typing import final


# Importable once merge_checkpoint has put scripts/lib on the path.


from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.checkpoint_run_test_support import use_forked_publisher
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, configure_test_environment
from scripts.style.style_reader_test_support import python_reader


def setUpModule() -> None:
    _ = unittest.enterModuleContext(python_reader())
    configure_test_environment()
    use_forked_publisher()


@final
class MergeCheckpointTests(MergeCheckpointFixture):
    def test_child_handoff_records_the_pushed_merge_in_the_style_ledger(self) -> None:
        _ = self.child_production()
        checkpoint = self.checkpoint()
        self.prepare_handoff_ledger(checkpoint)
        self.assertEqual(self.handoff_ledger_row(checkpoint), ("sent", ""))
        result = self.run_handoff(checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        merge = self.git("rev-parse", "HEAD")
        self.assertEqual(self.handoff_ledger_row(checkpoint), ("merged", merge))
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual(len(self.events("send.py")), 1)
        self.assertNotIn("hand-off ledger:", result.stdout)
        duplicate = self.run_handoff(checkpoint)
        self.assertEqual((duplicate.returncode, duplicate.stdout, duplicate.stderr),
                         (0, f"hand-off {checkpoint[:7]} already merged as {merge[:7]}\n", ""))
        self.assertEqual(self.handoff_ledger_row(checkpoint), ("merged", merge))
        self.assertEqual(len(self.events("send.py")), 2)
    def test_home_verify_stub_answers_when_bash_runs_it(self) -> None:
        """The home verify.sh stub accepts a build command from Bash."""
        verify = self.root / "home/.claude/scripts/direct/verify.sh"
        # Without a display, a stub that bash reads as shell fails at once and does not wait.
        environment = {key: value for key, value in self.env.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
        result = subprocess.run(["bash", str(verify), "build", "sample", "--release", "--attached"],
                                env=environment, capture_output=True, text=True, check=False,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.events("verify.sh")[-1], ["build", "sample", "--release", "--attached"])

    def test_duplicate_child_notice_records_a_ledger_write_missed_at_the_merge(self) -> None:
        _ = self.child_production()
        checkpoint = self.checkpoint()
        self.prepare_handoff_ledger(checkpoint)
        self.env["MERGE_CHECKPOINT_STYLE_LEDGER"] = str(self.bin / "style_ledger.py")
        self.assertEqual(self.run_handoff(checkpoint).returncode, 0)
        merge = self.git("rev-parse", "HEAD")
        self.assertEqual(self.handoff_ledger_row(checkpoint), ("sent", ""))
        self.env["MERGE_CHECKPOINT_STYLE_LEDGER"] = str(Path(__file__).resolve().parents[1] / "style/style_ledger.py")
        result = self.run_handoff(checkpoint)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, f"hand-off {checkpoint[:7]} already merged as {merge[:7]}\n", ""))
        self.assertEqual(self.handoff_ledger_row(checkpoint), ("merged", merge))
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(len(self.events("send.py")), 2)


if __name__ == "__main__":
    _ = unittest.main()
