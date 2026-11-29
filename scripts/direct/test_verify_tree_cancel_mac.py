"""Real verify entry point cancellation with private Cargo and Git fixtures."""
from __future__ import annotations

import unittest
from pathlib import Path

from scripts.build_queue import admission_protocol as wire, placement
from scripts.direct.verify_tree_cancel_test_support import VerifyTreeCancelFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyTreeCancelTests(VerifyTreeCancelFixture):
    def assert_mac_attempt_settled(self, verify_pid: int) -> None:
        try:
            self.assertEqual((self.control / "mac-cancelled").read_text(), "15")
        except FileNotFoundError:
            log = self.control / "mac-exit-recorder.log"
            detail = log.read_text().strip() if log.is_file() else "Verify did not start the recorder."
            self.fail(f"Mac cancellation marker is missing. Recorder log {log}: {detail}")
        with self.admission.loop_turn():
            reports = [saved.terminal_report for saved in self.admission.server.assignments.values()
                       if saved.assignment.owner.pid == verify_pid and saved.assignment.destination.target == "mac"]
        self.assertEqual(len(reports), 1, reports)
        report = reports[0]
        if not isinstance(report, placement.TerminalAttemptReport):
            self.fail(f"Mac attempt has no terminal report: {report}")
        self.assertEqual(report.outcome, placement.AttemptCancelled("the source tree changed"))
        self.assertIsInstance(report.path, placement.DispatchPathSettled)

    def forget_mac_assignment(self, verify_pid: int) -> None:
        with self.admission.loop_turn():
            server = self.admission.server
            (key, assignment), = [
                (key, saved.assignment) for key, saved in server.assignments.items()
                if saved.assignment.owner.pid == verify_pid and saved.assignment.destination.target == "mac"
            ]
            del server.assignments[key]
            del server.current_assignments[assignment.episode]
            # Remove the request so admission cannot assign the episode again.
            replies = server.handle_request(wire.CancelPlacement(
                f"forget-{assignment.attempt}", assignment.episode, assignment.owner, "the assignment was forgotten",
            ))
            self.assertEqual(replies, [wire.Ok()])

    def test_mac_offload_tree_edit_uses_runner_cancel_path_without_local_rerun(self) -> None:
        for index, scenario in enumerate(("published PID", "unpublished PID", "forgotten assignment")):
            if index:
                self.tearDown()
                self.assertTrue(self.doCleanups(), "The previous Mac cancellation fixture did not stop.")
                self.setUp()
            with self.subTest(scenario=scenario):
                environment = self.mac_environment()
                if scenario == "unpublished PID":
                    environment["TEST_MAC_UNPUBLISHED_PID"] = "1"
                process = self.start_verify("test", **environment)
                self.wait_for_running(self.control / "running", process)
                if not (self.control / "mac-attempt").exists():
                    self.end_group(process.pid)
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.fail("verify never used the offload runner: " + output + errors)
                if scenario == "unpublished PID":
                    self.wait_for_running(self.control / "mac-runner-unpublished", process)
                if scenario == "forgotten assignment":
                    self.forget_mac_assignment(process.pid)
                self.edit_source()
                _ = self.assert_cancelled(process, "test")
                if scenario == "forgotten assignment":
                    with self.assertRaises(FileNotFoundError):
                        _ = (self.control / "mac-cancelled").read_text()
                    log = (self.control / "mac-exit-recorder.log").read_text()
                    self.assertIn("Admission did not accept the Mac cancellation report:", log)
                    self.assertIn("unknown attempt", log)
                else:
                    self.assert_mac_attempt_settled(process.pid)
                self.assertEqual([args for args in self.cargo_calls() if args[:2] == ["nextest", "run"]], [],
                                 "Mac cancellation fell back to a local test run")

    def test_local_memory_wait_to_mac_preserves_existing_watcher(self) -> None:
        environment = self.mac_environment(local_first=True)
        _ = self.admission.occupy_host()
        low_memory = Path(self.environment["BUILDLOG_MEMINFO"])
        _ = low_memory.write_text("MemAvailable: 1024 kB\n")
        free_now = self.root / "free-now.py"
        self.write_tool(free_now, "raise SystemExit(0)\n")
        process = self.start_verify("test", **environment, BUILDLOG_MEMINFO=str(low_memory),
                                    BUILDLOG_MEM_POLL_S="1", VERIFY_MAC_TEST_SCRIPT=str(free_now),
                                    TEST_ROUTING_READY_EVENT=str(free_now))
        self.wait_for_running(self.control / "running", process)
        self.assertTrue((self.control / "mac-attempt").exists(), "memory wait never transferred to the Mac")
        self.edit_source()
        _ = self.assert_cancelled(process, "test")
        self.assert_mac_attempt_settled(process.pid)
        self.assertEqual([args for args in self.cargo_calls() if args[:2] == ["nextest", "run"]], [],
                         "memory-blocked local step reached Cargo")


if __name__ == "__main__":
    _ = unittest.main()
