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
        self.assert_stop_during_token_wait(signal.SIGTERM)

    def test_sigint_during_the_token_wait_leaves_no_board_entry(self) -> None:
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            self.skipTest("The caller ignores SIGINT.")
        self.assert_stop_during_token_wait(signal.SIGINT)

    def test_sighup_during_the_token_wait_leaves_no_board_entry(self) -> None:
        self.assert_stop_during_token_wait(signal.SIGHUP)

    def assert_stop_during_token_wait(self, signum: signal.Signals) -> None:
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
            os.kill(second.pid, signum)
            self.assertEqual(second.wait(timeout=TEST_HANG_GUARD_SECS), -signum)
            self.wait_for_group_exit(second.session_id, guardian=second.session_id)
            self.assertEqual(self.live_owned_processes(second), [],
                             "the token wait outlived its verify")
            self.assertEqual((lock / "holder_pid").read_text(), str(first.pid))
            self.assertEqual(list((board / "token_waiters").iterdir()), [])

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

    def test_a_stop_at_resume_releases_the_token_the_worker_took(self) -> None:
        board = self.root / "board"
        lock = board / "locks" / "cargo.d"
        stopped = self.root / "stopped-with-token"
        hook = self.root / "stop-before-resume.sh"
        _ = hook.write_text(r'''
set -T
stop_with_token() {
    if [[ "$0" == */wait.sh && "$BASH_COMMAND" == 'eval "exec $finish"' &&
            -r "$TEST_TOKEN_HOLDER" && ! -e "$TEST_STOPPED" &&
            $(< "$TEST_TOKEN_HOLDER") == "$$" ]]; then
        printf '%s\n' "$$" > "$TEST_STOPPED"
        kill -TERM "$$"
    fi
}
trap stop_with_token DEBUG
''')
        first = self.start_check({**self.environment, "UNIT_RUN_DIR": str(board),
                                  "UNIT_TEAM_ROLE": "first", "TEST_BLOCK": "1"})
        try:
            self.wait_for_running(self.root / "running", first)
            second = self.start_check({**self.environment, "UNIT_RUN_DIR": str(board), "UNIT_TEAM_ROLE": "second",
                                       "BASH_ENV": str(hook), "TEST_TOKEN_HOLDER": str(lock / "holder_pid"),
                                       "TEST_STOPPED": str(stopped)})
            wait_until((self.root / "second-acquiring").exists, self.root, processes=(second,))
            _ = (self.root / "release").touch()
            self.assertEqual(first.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            output = second.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(second.returncode, -signal.SIGTERM, output)
            self.assertEqual(stopped.read_text().strip(), str(second.pid))
            self.assertFalse(lock.exists(), output)
            self.assertEqual(list((board / "token_waiters").iterdir()), [])
            self.assertEqual(len((self.root / "cargo-calls").read_text().splitlines()), 1, output)
            self.wait_for_group_exit(second.session_id, guardian=second.session_id)
        finally:
            _ = (self.root / "release").touch()
