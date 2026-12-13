"""Real verify.sh token cancellation behavior."""
from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch

import os
import signal
import subprocess
import sys
from unittest.mock import patch
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.direct.verify_token_wait_test_support import VERIFY
from scripts.direct.verify_token_ownership_test_support import VerifyTokenOwnershipFixture
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyTokenCancellationTests(VerifyTokenOwnershipFixture):
    def test_sigterm_during_the_final_watch_check_runs_the_stop_hook(self) -> None:
        systemctl = self.root / "stubs/systemctl"
        # Signal the waiter before the liveness check returns inactive.
        _ = systemctl.write_text('#!/bin/sh\nkill -TERM "$PPID" || exit 1\nexit 3\n')
        systemctl.chmod(0o755)
        waiter = VERIFY.parent.parent / "lib" / "wait.sh"
        result = subprocess.run(
            ["bash", str(waiter), "--unit", "fixture", "--interval", str(TEST_HANG_GUARD_SECS),
             "--on-stop", 'printf "%s\\n" "$WAIT_END"'],
            env=self.environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)
        self.assertEqual(result.stdout, "stopped TERM\n")

    def test_group_cleanup_ends_without_pidfd_support(self) -> None:
        child = self.enterContext(launch([sys.executable, "-c", "import signal; signal.pause()"],
                                         env=verify_test_environment()))
        try:
            # Pin the race where a killed member is still visible in the first
            # snapshot, so portable cleanup must take its polling branch.
            with patch.object(os, "pidfd_open", side_effect=AttributeError("pidfd_open unavailable"),
                              create=True), patch.object(self, "live_group_processes",
                                                         side_effect=[[child.pid], []]):
                self.end_group(child.pid)
            self.assertNotEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            self.assertEqual(self.live_group_processes(child.pid), [])
        finally:
            if child.poll() is None:
                child.kill()
            _ = child.wait(timeout=TEST_HANG_GUARD_SECS)

    def test_sigterm_during_the_token_wait_exits_at_once_and_leaves_no_board_entry(self) -> None:
        board = self.root / "board"
        lock = board / "locks" / "cargo.d"
        first = self.enterContext(launch(["bash", str(VERIFY), "check", "sample"], cwd=self.root,
                                 env={**self.environment, "UNIT_RUN_DIR": str(board),
                                      "UNIT_TEAM_ROLE": "first", "TEST_BLOCK": "1"},
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        second: ManagedProcess[bytes] | None = None
        try:
            self.wait_for_running(self.root / "running", first)
            second = self.enterContext(launch(["bash", str(VERIFY), "check", "sample"], cwd=self.root,
                                      env={**self.environment, "UNIT_RUN_DIR": str(board),
                                           "UNIT_TEAM_ROLE": "second"},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            acquiring = self.root / "second-acquiring"
            wait_until(acquiring.exists, self.root, TEST_HANG_GUARD_SECS, processes=(second,))
            self.assertIsNone(second.poll(), "second verify exited before it waited for the token")

            # The signal goes to verify alone, as a caller's kill would.
            os.kill(second.pid, signal.SIGTERM)
            self.assertEqual(second.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
            self.wait_for_group_exit(second.session_id, guardian=second.session_id)
            self.assertEqual(self.live_owned_processes(second), [],
                             "the token wait outlived its verify")
            self.assertEqual((lock / "holder_pid").read_text(), str(first.pid))

            _ = (self.root / "release").touch()
            self.assertEqual(first.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            self.assertFalse(lock.exists())
            self.assertNotIn("[second] claim", (board / "board.log").read_text())
        finally:
            _ = (self.root / "release").touch()
            for process in (second, first):
                if process is not None:
                    if process.poll() is None:
                        self.end_group(process.pid)
                    _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
