"""Check Mac runner results, cache use and fetch failures."""

from __future__ import annotations
import signal
import subprocess
import sys
import unittest
from typing import final
from unittest import mock
from scripts.build_queue import admission_protocol as wire, admission_service as service
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct import verify_mac_offload_test_support
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct.verify_mac_only_test_support import VerifyMacOnlyFixture


@final
class VerifyMacOnlyTests(VerifyMacOnlyFixture):
    def routing_result(self) -> subprocess.CompletedProcess[str]:
        """Check caller routing through the real placement command."""
        return self.verify("test", "sample", "--mac", "needs macOS", "--no-cache")

    def test_mac_failure_keeps_runner_status(self) -> None:
        result = self.mac_result(extra={
            "TEST_RUNNER_MAC": "failed", "TEST_RUNNER_STATUS": "42"})
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac"], "failed")
        self.assertEqual(self.last_call()["status"], 42)
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_only_mac_pass_answers_a_mac_only_call(self) -> None:
        local = self.verify("test", "sample", "--local", "needs Linux")
        self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
        self.clear_observations()
        remote = self.verify("test", "sample", "--mac", "needs macOS", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(remote.returncode, 0, remote.stdout + remote.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.clear_observations()
        reused = self.verify("test", "sample", "--mac", "another reason")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])

    def test_mac_pass_published_during_placement_takes_no_run_slot(self) -> None:
        passed = self.verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        cached, = self.saved_results()
        contents = cached.read_bytes()
        cached.unlink()
        self.clear_observations()
        fixture = caller_admission(self, self.root, self.environment)
        handle = fixture.server.handle_request
        requests: list[wire.VerifyRunSlotRequest] = []

        def publish(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                    ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest) and not cached.exists():
                _ = cached.write_bytes(contents)
            if isinstance(request, wire.VerifyRunSlotRequest):
                requests.append(request)
            return handle(request, connection)

        with mock.patch.object(fixture.server, "handle_request", side_effect=publish):
            reused = self.verify("test", "sample", "--mac", "why")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertFalse(requests)
        self.assertEqual(self.runner_events(), [])

    def test_local_first_target_is_skipped_for_mac_only(self) -> None:
        config = self.root / "build_targets.conf"
        _ = config.write_text(config.read_text().replace("targets=mac,natedev", "targets=natedev,mac"))
        self.environment.update({"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        result = self.routing_result()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])

    def test_forwarding_and_fetch_strip_flags_and_bypass_cache(self) -> None:
        passed = {"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0", "TEST_RUNNER_FETCH": "fetched", "SHOTS": "", "OTHER_SHOTS": "a secret\nvalue"}
        first = self.verify("test", "sample", extra=passed)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        cache = {path: path.read_bytes() for path in self.saved_results()}
        for arguments, forwarded in (
            (("--env", "SHOTS", "sample", "--mac", "why", "--env", "OTHER_SHOTS", "--env", "SHOTS"), ["--env", "SHOTS", "--env", "OTHER_SHOTS", "--env", "SHOTS"]),
            (("sample", "--fetch", "target/shots/", "--mac", "why"), ["--fetch", "target/shots"]),
        ):
            with self.subTest(arguments=arguments):
                self.clear_observations()
                result = self.verify("test", *arguments, extra=passed)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                event = self.runner_events()[0]
                index = event["args"].index(forwarded[0])
                self.assertEqual(event["args"][index:index + len(forwarded)], forwarded)
                self.assertNotIn("a secret\nvalue", event["args"])
                self.assertNotIn("--mac", event["args"])
                self.assertEqual(self.last_call()["command"], "test sample")
                self.assertEqual({path: path.read_bytes() for path in self.saved_results()}, cache)
                self.assertEqual(self.local_runs(), [])

    def test_missing_fetch_result_fails_pass_but_not_mac_failure(self) -> None:
        # verify.sh prints a fetch word as the runner wrote it, so one written word and an absent word cover it.
        for word in ("missing", "absent"):
            with self.subTest(word=word):
                self.clear_observations()
                result = self.mac_result(fetch="target/shots", extra={
                    "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
                    **({"TEST_RUNNER_FETCH": word} if word != "absent" else {})})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                expected = "failed" if word == "absent" else word
                self.assertIn(f"--fetch target/shots brought nothing back ({expected}).", result.stderr)
                self.assertEqual(self.last_call()["mac"], "passed_full")
                self.assertEqual(self.last_call()["outcome"], "failed")
                self.assertEqual(self.last_call()["status"], 2)
                self.assertEqual(self.local_runs(), [])
                self.assertEqual(self.saved_results(), [])
        result = self.mac_result(fetch="target/shots", extra={
            "TEST_RUNNER_MAC": "failed", "TEST_RUNNER_STATUS": "42", "TEST_RUNNER_FETCH": "missing"})
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)

    def test_missing_runner_refuses_instead_of_running_locally(self) -> None:
        self.runner.unlink()
        result = self.mac_result(extra={})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the Mac runner gave no usable result", result.stderr)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac_reason"], "runner")

    def test_fixture_reports_and_reaps_a_marked_process_that_outlives_the_test(self) -> None:
        ready = self.runner_state / "leaked-child-ready"
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, sys; from pathlib import Path; Path(sys.argv[1]).touch(); signal.pause()",
             str(ready)],
            env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.wait_for_path(ready, (child,))
            # Expire the leak wait while the real marked child remains alive.
            with mock.patch.object(verify_mac_offload_test_support, "TEST_HANG_GUARD_SECS", 0):
                with self.assertRaisesRegex(AssertionError, "processes outlived the test"):
                    self.assert_nothing_outlives()
            output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, -signal.SIGKILL, output + errors)
        finally:
            if child.poll() is None:
                child.kill()
            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)


if __name__ == "__main__":
    _ = unittest.main()
