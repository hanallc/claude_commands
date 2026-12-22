"""Check SSH routing with private verification processes."""
from __future__ import annotations

from pathlib import Path
from unittest import mock

from scripts.aws_target.gate_pin import UNPINNED
from scripts.build_queue import (
    admission_protocol as wire, admission_service as service, execution_identity, placement,
)
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_dev_features_test_support import add_dev_features
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture


class VerifySshRoutingTests(VerifySshRoutingFixture):
    def test_pinned_check_skips_the_initial_local_token(self) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        result = self.verify("check", "sample", "--target", "mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        event, = self.ssh_events()
        self.assertEqual(event["target"], "mac")
        self.assertFalse(event["token_held"])
        self.assertFalse(any(row["args"][:1] == ["check"] for row in self.cargo_events()))
        self.assertEqual(self.admission.history(), [])

    def test_pinned_target_refusal_keeps_the_reason_and_never_runs_locally(self) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        self.write_executable(self.runner, support.SSH_RUNNER.replace(
            '    elif mode == "runtime-version-mismatch":',
            '    elif mode == "nextest-setup-failed":\n'
            + '        wire = verdict_lines(offload.MAC_NEXTTEST_SETUP_FAILURE) + "mac_cleanup=0\\n"\n'
            + '        status = 101\n'
            + '    elif mode == "runtime-version-mismatch":'))
        result = self.verify("test", "sample", "--target", "mac",
                             extra={"TEST_SSH_MODES": '{"mac":"nextest-setup-failed"}'})
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test on the Mac refused: the Mac claim state cannot be read; nothing ran on natedev.", result.stderr)
        self.assertIn("not running on the Mac (state)", result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), [])
        self.assertEqual(self.attempts()[-1]["reason"], "state")

        with self.admission.loop_turn():
            saved = [saved for saved in self.admission.server.assignments.values()
                     if isinstance(saved.permission, placement.PermissionConsumed)]
            self.assertTrue(saved)
            for attempt in saved:
                if isinstance(attempt.state, placement.CurrentAssignment):
                    submitted = self.admission.server.placement_requests[attempt.assignment.episode]
                    key = self.admission.server.host_evidence_key(submitted, attempt.assignment.destination)
                    self.admission.server.publish_host_evidence(self.admission.server.host_probe(key))
        _ = self.admission.run_pass()
        with self.admission.loop_turn():
            self.assertTrue(all(isinstance(self.admission.server.assignments[execution_identity.attempt_key(
                attempt.assignment.episode, attempt.assignment.attempt)].state, placement.ClosedAssignment)
                for attempt in saved), repr(saved) + result.stdout + result.stderr)

    def test_prelaunch_failure_ends_pinned_and_placed_builds_after_one_attempt(self) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        _ = self.hold_memory()
        self.write_executable(self.runner, r'''
import os
from pathlib import Path
import sys

assert "--assignment-file" in sys.argv
with (Path(os.environ["TEST_RUNNER_STATE"]) / "source-captures").open("a") as attempts:
    attempts.write("capture\n")
Path(sys.argv[sys.argv.index("--result") + 1]).write_text(
    "mac=prelaunch_failed\nreason=history_key_unavailable\nseconds=0\n")
print("The build did not run on mac. Fix the source refusal (IgnoredInput).")
raise SystemExit(15)
''')
        captures = self.runner_state / "source-captures"
        for target in (("--target", "mac"), ()):
            with self.subTest(pinned=bool(target)):
                captures.unlink(missing_ok=True)
                result = self.verify("check", "sample", *target)
                self.assertEqual(result.returncode, 15, result.stdout + result.stderr)
                self.assertEqual(captures.read_text().splitlines(), ["capture"])
                self.assertEqual(result.stdout.count("The build did not run on mac."), 1)
                self.assertEqual(self.local_runs(), [])

    def test_pinned_gpu_omits_workspace_dev_features_only_for_test(self) -> None:
        self.configure_hana_gpu()
        add_dev_features(self.root, '["hana/dynamic_linking"]')
        _ = Path(self.environment["LINT_CONFIG_READER"]).write_text("lint_config_enabled() { return 0; }\n")
        requests: list[wire.PlacementRequest] = []
        reason = "The fixture closed placement before launch"
        rule = self.admission.server._machine_rule  # pyright: ignore[reportPrivateUsage]

        def close_placement(request: wire.Request, connection: service.Connection | service.NoConnection
                            ) -> wire.Request | wire.Refused | wire.PlacementWait:
            # The queue applies the producer's pin, so the test reads the request that the queue made (L2602 part a).
            ruled = rule(request, connection)
            if isinstance(ruled, wire.PlacementRequest):
                requests.append(ruled)
                if ruled.constraints.selection == placement.PinnedHost("hana-gpu"):
                    return wire.Refused(reason)
            return ruled

        with mock.patch.object(self.admission.server, "_machine_rule", side_effect=close_placement):
            result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu")
            check = self.verify("check", "sample", "--target", "hana-gpu")
            lint = self.verify("lint", "--check", "--target", "hana-gpu")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertEqual(check.returncode, 2, check.stdout + check.stderr)
        mend = ("env", "RUSTC_WRAPPER=", "cargo", "mend", "--all-targets", "--workspace", "--fail-on-warn")
        nextest = (
            "cargo", "nextest", "run", "--no-fail-fast", "--workspace", "--test", "shader_variants",
            "-E", "package(sample)")
        workspace_check = ("cargo", "check", "--workspace", "--all-targets", "--features", "hana/dynamic_linking")
        commands = list(dict.fromkeys((request.constraints.selection, request.constraints.command)
                                      for request in requests))
        self.assertEqual(commands, [(placement.PinnedHost("hana-gpu"), command)
                                   for command in (nextest, workspace_check, mend)], lint.stdout + lint.stderr)
        request, check_request = requests[:2]
        self.assertEqual(request.constraints.hana_gpu_region, UNPINNED)
        self.assertEqual(check_request.constraints.hana_gpu_region, UNPINNED)
        candidate, = request.constraints.candidates
        self.assertEqual(candidate.destination.target, "hana-gpu")
        self.assertIsInstance(candidate.eligibility, placement.AllowedHost)
        self.assertEqual(lint.returncode, 2, lint.stdout + lint.stderr)
        self.assertFalse(any(event["args"][:2] == ["mend", "--all-targets"] for event in self.cargo_events()))
        # The queue's rule refuses the pinned step, so verify.sh prints the refusal of the queue reply (L2602 part a).
        self.assertEqual(output.count(f"verify.sh: target hana-gpu refused: admission service unavailable: {reason}\n"), 1, output)
        self.assertEqual(self.local_runs(), [])

    def test_pinned_test_keeps_its_live_record_until_mac_becomes_available(self) -> None:
        self.assert_pinned_wait_keeps_its_live_record("test")

    def test_pinned_check_keeps_its_live_record_until_mac_becomes_available(self) -> None:
        self.assert_pinned_wait_keeps_its_live_record("check")

    def test_pinned_target_rejects_unknown_names_and_accepts_natedev(self) -> None:
        result = self.verify("test", "sample", "--target", "unknown")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown SSH target: unknown", result.stderr)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(self.local_runs(), [])
        result = self.verify("test", "sample", "--target", "natedev")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(len(self.local_runs()), 1)
