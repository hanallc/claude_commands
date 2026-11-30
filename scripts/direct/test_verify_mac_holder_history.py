"""Real verify.sh Mac holder history with disposable tools."""
from __future__ import annotations

import unittest
from scripts.direct.verify_mac_offload_test_support import RUNNER_STUB
from typing import final
from scripts.build_hold import build_hold
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class VerifyMacHolderHistoryTests(VerifyMacOffloadFixture):
    def test_busy_retry_to_blocked_or_malformed_answer_clears_call_holder(self) -> None:
        for case, (mode, reason, expected) in enumerate((("declined", "blocked", "blocked"), ("none", "", "runner"))):
            if case:
                # Each case starts from the class seed with a new fixture root.
                self.doCleanups()
                self.setUp()
            _ = self.routing_fixture()
            process = self.start_routing(pause_retry=True)
            # start_routing sets a successful final answer; select this case's answer here.
            self.write_executable(self.runner, RUNNER_STUB.replace(
                'mode = os.environ.get("TEST_RUNNER_MAC", "declined")', f'mode = "{mode}"').replace(
                'os.environ.get("TEST_RUNNER_REASON", "")', f'"{reason}"'))
            _ = (self.runner_state / "mac-free").write_text("free\n")
            _ = (self.runner_state / "continue-sleep").write_text("continue\n")
            self.wait_for_path(self.runner_state / "retry-running")
            with self.hold_environment():
                build_hold.holder_path(build_hold.holder_directory(), "hana").unlink()
            _ = (self.runner_state / "continue-retry").write_text("continue\n")
            _ = (self.runner_state / "continue-sleep-2").write_text("continue\n")
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertEqual(self.last_call()["mac_reason"], expected)
            self.assertEqual(self.last_call()["mac_holder"], "")

if __name__ == "__main__":
    _ = unittest.main()
