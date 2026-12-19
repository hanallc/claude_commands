"""Real verify.sh Mac signal boundaries with disposable tools."""
from __future__ import annotations

import unittest
import json
from pathlib import Path
from typing import cast, final
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.direct.verify_metadata import CargoMetadata
import signal
from scripts.lib.process_group import fixture_process_lifeline, signal_descendant
from scripts.lib.process_start import Gone, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class VerifyMacSignalBoundariesTests(VerifyMacOffloadFixture):
    def test_each_verb_uses_its_first_step_route(self) -> None:
        for arguments, attempts in ((("check", "sample"), 1), (("lint", "sample"), 0), (("final",), 0)):
            with self.subTest(arguments=arguments):
                self.clear_observations()
                result = self.verify(*arguments)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(self.runner_events()), attempts)

    def test_signal_before_runner_start_removes_result_without_local_work(self) -> None:
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            for before_pid in (False, True):
                with self.subTest(signal_number=signal_number, before_pid=before_pid):
                    if signal_number == signal.SIGINT and signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
                        self.skipTest("The caller ignores SIGINT.")
                    if signal_number != signal.SIGTERM or before_pid:
                        # Start each stop with a clean case, including after a failed stop.
                        self.assertTrue(self.doCleanups())
                        self.setUp()
                    self.check_signal_before_runner_start(delay_tee=False, before_pid=before_pid,
                                                          signal_number=signal_number)

    def test_group_stop_after_runner_pid_assignment_cleans_up(self) -> None:
        for signal_number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal_number=signal_number):
                if signal_number == signal.SIGINT and signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
                    self.skipTest("The caller ignores SIGINT.")
                if signal_number != signal.SIGTERM:
                    self.assertTrue(self.doCleanups())
                    self.setUp()
                self.check_signal_before_runner_start(
                    delay_tee=False, signal_number=signal_number, signal_group=True,
                )

    def test_signal_before_delayed_tee_opens_leaves_no_temp_log(self) -> None:
        self.check_signal_before_runner_start(delay_tee=True)

    def test_check_stop_before_delayed_tee_opens_leaves_no_temp_log(self) -> None:
        self.check_signal_before_runner_start(delay_tee=True, command="check")

    def test_build_stop_before_delayed_tee_opens_leaves_no_temp_log(self) -> None:
        self.check_signal_before_runner_start(delay_tee=True, command="build")

    def test_stop_removes_a_marker_written_by_the_live_verify_helper(self) -> None:
        self.check_signal_before_runner_start(delay_tee=False, before_pid=True, signal_helper=True)

    def test_sigint_during_the_mac_wait_removes_the_log(self) -> None:
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            self.skipTest("The caller ignores SIGINT.")
        self.check_signal_before_runner_start(delay_tee=False, in_waiter=True, signal_number=signal.SIGINT)

    def test_mac_wait_detects_a_helper_that_did_not_stop(self) -> None:
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            self.skipTest("The caller ignores SIGINT.")
        # Remove the stop only in the private script for this test.
        source = self.verify_script.read_text()
        stop = '    if [[ "$VERIFY_WAIT_KIND" != placement-request ]]; then stop_verify_helper; fi'
        self.assertEqual(source.count(stop), 1)
        try:
            _ = self.verify_script.write_text(source.replace(stop, ""))
            with self.assertRaisesRegex(AssertionError, r"Verify helper [0-9]+ has state Started during the Mac wait"):
                self.check_signal_before_runner_start(delay_tee=False, in_waiter=True, signal_number=signal.SIGINT)
        finally:
            _ = self.verify_script.write_text(source)

    def check_signal_before_runner_start(self, *, delay_tee: bool, command: str = "test",
                                        before_pid: bool = False, signal_helper: bool = False,
                                        in_waiter: bool = False, signal_group: bool = False,
                                        signal_number: signal.Signals = signal.SIGTERM) -> None:
        if command == "build":
            source = self.root / "src/main.rs"
            _ = source.write_text("fn main() {}\n")
            metadata = cast(CargoMetadata, json.loads(self.environment["TEST_METADATA"]))
            metadata["target_directory"] = str(self.root / "target")
            metadata["packages"][0]["targets"].append({
                "name": "sample", "kind": ["bin"], "test": True, "src_path": str(source),
                "required-features": [],
            })
            self.environment["TEST_METADATA"] = json.dumps(metadata)
        marker = self.runner_state / "before-runner"
        pid_boundary = self.runner_state / "pid-boundary"
        parent_hold = self.runner_state / "parent-hold"
        self.enterContext(fixture_process_lifeline(parent_hold))
        helper_identity = self.runner_state / "helper-identity"
        gate = self.root / "debug-gate.sh"
        tee_gate = '''tee() {
    "$TEST_REAL_PYTHON" "$TEST_WAIT_HELPER" "$TEST_TEE_RELEASE"
    command tee "$@"
}
''' if delay_tee else ""
        _ = gate.write_text(
            "set -T\n"
            + tee_gate
            + r'''hold_at_pid_boundary() {
    local hold_fd unused
    exec {hold_fd}<"$TEST_PARENT_HOLD"
    printf '%s\n' "$1" > "$TEST_PID_BOUNDARY"
    # A signal interrupts the builtin read and runs Verify's stop trap.
    IFS= read -r -u "$hold_fd" unused || true
    exec {hold_fd}<&-
}
before_mac_runner() {
    if [[ "${TEST_MAC_WAITER_PID:-}" == "$BASHPID" && "$0" == */lib/wait.sh &&
            "$BASH_COMMAND" == handle_stop_request ]]; then
        trap - DEBUG
        printf 'waiter:%s\n' "$BASHPID" > "$TEST_PID_BOUNDARY"
    fi
    if [[ "$BASHPID" == "$$" ]]; then
        if [[ "$TEST_SIGNAL_BEFORE_PID" == 1 && ( "$BASH_COMMAND" == 'MAC_RUNNER_PID=$!' ||
                "$BASH_COMMAND" == 'IFS= read -r -u "$mac_ready_fd" MAC_RUNNER_PID' ) ]]; then
            trap - DEBUG
            if [[ -n "$TEST_HELPER_IDENTITY" ]]; then
                printf '%s\n' "$VERIFY_HELPER_PID" "$VERIFY_HELPER_LOCK.signal" > "$TEST_HELPER_IDENTITY"
            fi
            hold_at_pid_boundary "before:${MAC_RUNNER_PID:-unassigned}"
        elif [[ "$TEST_SIGNAL_BEFORE_PID" == 0 && ( "$BASH_COMMAND" == 'wait "$MAC_RUNNER_PID"' ||
                "$BASH_COMMAND" == 'exec_verify_wait mac-runner '* ) ]]; then
            trap - DEBUG
            if [[ "$TEST_STOP_IN_WAITER" == 1 ]]; then
                printf '%s\n' "${VERIFY_HELPER_PID:?}" > "$TEST_HELPER_IDENTITY"
                export TEST_MAC_WAITER_PID=$BASHPID
            else
                # Hold Verify before it can exec wait.sh and lose its pending trap.
                hold_at_pid_boundary "after:$MAC_RUNNER_PID"
            fi
        fi
    fi
    if [[ "$BASH_COMMAND" == *'"$runner"'* && "$BASH_COMMAND" == *'"${runner_args[@]}"'* ]]; then
        trap - DEBUG
        printf '%s\n' "$MAC_LOG_FILE" > "$TEST_BEFORE_RUNNER_MARKER"
        "$TEST_REAL_PYTHON" "$TEST_WAIT_HELPER" "$TEST_CONTINUE_RUNNER"
    fi
}
trap before_mac_runner DEBUG
''',
            encoding="utf-8",
        )
        process = self.start_verify(
            command,
            "sample",
            "--target", "mac",
            "--no-cache",
            extra={
                "BASH_ENV": str(gate),
                "TEST_BEFORE_RUNNER_MARKER": str(marker),
                "TEST_CONTINUE_RUNNER": str(self.runner_state / "continue-runner"),
                "TEST_TEE_RELEASE": str(self.runner_state / "release-tee"),
                "TEST_SIGNAL_BEFORE_PID": "1" if before_pid else "0",
                "TEST_STOP_IN_WAITER": "1" if in_waiter else "0",
                "TEST_PID_BOUNDARY": str(pid_boundary),
                "TEST_HELPER_IDENTITY": str(helper_identity) if signal_helper or in_waiter else "",
                "TEST_PARENT_HOLD": str(parent_hold),
            },
        )
        try:
            self.wait_until(lambda: marker.exists() and bool(marker.read_text()),
                            "the runner boundary", (process,), directory=marker.parent)
            self.wait_until(lambda: pid_boundary.exists() and bool(pid_boundary.read_text()),
                            "the PID assignment boundary", (process,), directory=pid_boundary.parent)
            if signal_helper:
                helper_pid, helper_marker_path = helper_identity.read_text().splitlines()
                helper_marker = Path(helper_marker_path)
                signal_descendant(int(helper_pid), signal_number)
                self.wait_until(
                    lambda: helper_marker.exists() and helper_marker.read_text() == f"{signal_number.value}\n",
                    "the signal marker from the live helper", (process,), directory=helper_marker.parent,
                )
            if before_pid:
                self.assertEqual(pid_boundary.read_text().strip(), "before:unassigned")
            elif in_waiter:
                self.assertEqual(pid_boundary.read_text().strip(), f"waiter:{process.pid}")
                pid = int(helper_identity.read_text())
                state = process_start(pid)
                self.assertIsInstance(state, Gone,
                                      f"Verify helper {pid} has state {type(state).__name__} during the Mac wait")
            else:
                self.assertGreater(int(pid_boundary.read_text().strip().removeprefix("after:")), 0)
            if signal_group:
                process.send_group_signal(signal_number)
            else:
                process.send_signal(signal_number)
            # The parent removes the log after it stops the runner.
            log = Path(marker.read_text().strip())
            self.wait_until(lambda: not log.exists(), "the Mac log removal", (process,), directory=log.parent)
            (self.runner_state / "continue-runner").touch()
            if delay_tee:
                (self.runner_state / "release-tee").touch()
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            if signal_group:
                self.assert_nothing_outlives(guardian=process.session_id)
        finally:
            self.stop_verify(process)

        self.assertEqual(
            process.returncode, 128 + signal_number, output + errors
        )
        self.assertFalse((self.runner_state / "runner-started").exists())
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertFalse(Path(self.environment["TEST_TOKEN_RECORD"]).exists())
        self.assertEqual(list((self.root / "tmp").iterdir()), [])


if __name__ == "__main__":
    _ = unittest.main()
