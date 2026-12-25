"""Real verify.sh token queue behavior."""
from __future__ import annotations

import subprocess
import unittest
from typing import cast
from scripts.direct.verify_token_ownership_test_support import VerifyTokenOwnershipFixture
from scripts.direct.verify_token_wait_test_support import VERIFY
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyTokenQueueTests(VerifyTokenOwnershipFixture):
    def test_a_newer_call_supersedes_an_older_call_still_waiting_for_the_token(self) -> None:
        board = self.root / "board"
        shared = {**self.environment, "UNIT_RUN_DIR": str(board)}
        holder = self.start_check({**shared, "UNIT_TEAM_ROLE": "peer", "TEST_BLOCK": "1"})
        try:
            self.wait_for_running(self.root / "running", holder)
            older = self.start_check({**shared, "UNIT_TEAM_ROLE": "impl"})
            self.wait_for_running(self.root / "second-acquiring", older)
            newer = self.start_check({**shared, "UNIT_TEAM_ROLE": "impl"})
            older_output, older_errors = older.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(older.returncode, 76, older_output + older_errors)
            self.assertIn("superseded by a newer check call", older_output)
            self.assertIn("nothing needs a repair", older_output)
            self.assertIsNone(newer.poll(), "the newer call must still wait for the peer's token")
            _ = (self.root / "release").touch()
            newer_output = newer.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(newer.returncode, 0, newer_output)
            holder_output = holder.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(holder.returncode, 0, holder_output)
        finally:
            _ = (self.root / "release").touch()
        superseded = [record for record in self.records() if f"-{older.pid}-" in cast(str, record["id"])]
        self.assertEqual([(record["outcome"], record["status"]) for record in superseded], [("superseded", 76)])
        self.assertEqual(list((board / "token_waiters").iterdir()), [])

    def test_a_call_that_holds_the_token_runs_on_when_a_newer_call_starts(self) -> None:
        board = self.root / "board"
        shared = {**self.environment, "UNIT_RUN_DIR": str(board), "UNIT_TEAM_ROLE": "impl"}
        holder = self.start_check({**shared, "TEST_BLOCK": "1"})
        try:
            self.wait_for_running(self.root / "running", holder)
            newer = self.start_check(shared)
            self.wait_for_waiter(board, newer)
            self.assertIsNone(holder.poll(), "the call that holds the token must run on")
            _ = (self.root / "release").touch()
            holder_output = holder.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(holder.returncode, 0, holder_output)
            newer_output = newer.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(newer.returncode, 0, newer_output)
        finally:
            _ = (self.root / "release").touch()
        self.assertEqual(sorted(cast(str, record["outcome"]) for record in self.records()), ["ran", "ran"])

    def test_a_workspace_lint_ends_a_waiting_package_lint_and_not_the_reverse(self) -> None:
        board = self.root / "board"
        shared = {**self.environment, "UNIT_RUN_DIR": str(board)}

        lints: list[ManagedProcess[str]] = []

        def start_lint(*package: str) -> ManagedProcess[str]:
            process = self.enterContext(launch(
                ["bash", str(VERIFY), "lint", *package], cwd=self.root, env={**shared, "UNIT_TEAM_ROLE": "impl"},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            lints.append(process)
            return process

        holder = self.start_check({**shared, "UNIT_TEAM_ROLE": "peer", "TEST_BLOCK": "1"})
        try:
            self.wait_for_running(self.root / "running", holder)
            package = start_lint("sample")
            self.wait_for_waiter(board, package)
            workspace = start_lint()
            output, errors = package.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(package.returncode, 76, output + errors)
            self.wait_for_waiter(board, workspace)
            newer = start_lint("sample")
            self.wait_for_waiter(board, newer)
            self.assertEqual(list((board / "token_waiters").glob("*.superseded")), [])
            self.assertIsNone(workspace.poll(), "a package lint must not end the workspace lint")
        finally:
            _ = (self.root / "release").touch()
            for process in (*lints, holder):
                if process.poll() is None:
                    self.end_group(process.pid)
                _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_a_newer_package_lint_ends_only_an_older_lint_of_the_same_package(self) -> None:
        older = self.enterContext(launch(["bash", "-c", 'read -r -t "$1" _; :', "verify.sh", str(TEST_HANG_GUARD_SECS)],
                                         env=verify_test_environment(), stdin=subprocess.PIPE))
        waiters = self.root / "token_waiters"
        waiters.mkdir()
        script = self.root / "supersede.sh"
        _ = script.write_text("\n".join((
            "set -euo pipefail",
            shell_functions(VERIFY, "hash_stream", "token_waiters_key", "supersede_older_waiters",
                            "token_waiter_runs_verify"),
            'CMD=lint TOKEN_WAITERS_DIR=$1 OLDER_PID=$2; ARGS=("$3" ${5:+"$5"}); older_key=$(token_waiters_key)',
            'printf %s "${5:-.${3:---all}}" > "$1/impl.$older_key.1000000.$OLDER_PID"',
            'ARGS=("$4" ${5:+"$5"}); LINT_RECORD_SCOPE=""',
            'if [[ -z "${5:-}" ]]; then LINT_RECORD_SCOPE=".${4:---all}"; fi',
            "TOKEN_WAITER_PREFIX=impl.$(token_waiters_key)",
            'TOKEN_WAITER_FILE="$1/$TOKEN_WAITER_PREFIX.2000000.$$"',
            "supersede_older_waiters",
        )))
        for older_package, newer_package, option, ended in (
                ("alpha", "alpha", "", True), ("alpha", "", "", True), ("", "", "", True),
                ("", "alpha", "", False), ("beta", "alpha", "", False),
                ("alpha", "", "--check", True), ("", "alpha", "--check", True), ("beta", "alpha", "--check", True)):
            with self.subTest(older=older_package, newer=newer_package, option=option):
                result = subprocess.run(
                    ["bash", str(script), str(waiters), str(older.pid), older_package, newer_package, option],
                    env=verify_test_environment(), cwd=self.root, text=True, capture_output=True,
                    timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(bool(list(waiters.glob("*.superseded"))), ended)
                for path in waiters.iterdir():
                    path.unlink()


if __name__ == "__main__":
    _ = unittest.main()
