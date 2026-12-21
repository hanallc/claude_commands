"""Check Mac routing after refusals and failed probes."""

from __future__ import annotations
import json
import shlex
import subprocess
import time
import unittest
from pathlib import Path
from typing import cast, final
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.direct.verify_mac_offload_test_support import VERIFY
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_supervisor import ManagedProcess
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct.verify_mac_only_test_support import VerifyMacOnlyFixture


@final
class VerifyMacOnlyTests(VerifyMacOnlyFixture):
    def refusal_texts(self, reasons: list[str]) -> dict[str, str]:
        """Read the mac_only_refuse text of each reason in one shell process."""
        output = self.root / "refusal-texts"
        output.mkdir(exist_ok=True)
        script = shell_functions(VERIFY, "mac_only_refuse") + "note_event() { :; }\nCMD=test PKG=sample\n" + "".join(
            f"( mac_only_refuse {shlex.quote(reason)} ) 2>{shlex.quote(str(output / reason))}\n" for reason in reasons)
        _ = subprocess.run(["bash", "-c", script], cwd=self.root, env=self.environment, check=False,
                           timeout=TEST_HANG_GUARD_SECS)
        return {reason: (output / reason).read_text() for reason in reasons}

    def test_runner_refusals_stay_on_the_mac_and_unreachable_retries(self) -> None:
        reasons = {
            "blocked": "the Mac is blocked (/build:status names the holder and when it lifts)",
            "unreachable": "the Mac cannot be reached (/build:status --probe)",
            "backoff": "the Mac was unreachable a short time ago (retry backoff)",
            "disk": "the Mac is below its free-space floor", "off": "Mac offload is off",
            "repo": "this repository has no Mac setting", "linux_only": "the step covers a package that is Linux only on the Mac",
            "state": "the Mac claim state cannot be read", "copy": "the tree copy to the Mac failed",
            "no_tests": "no test matched on the Mac", "lost": "the link to the Mac dropped during the run",
            "runner": "the Mac runner gave no usable result",
        }
        texts = self.refusal_texts(list(reasons))
        for reason, text in reasons.items():
            with self.subTest(reason=reason):
                self.assertEqual(texts[reason], f"verify.sh: test on the Mac refused: {text}; nothing ran on natedev.\n")
        for reason in ("off", "blocked", "lost", "runner"):
            text = reasons[reason]
            with self.subTest(reason=reason, run="full"):
                self.clear_observations()
                mode = "lost" if reason == "lost" else "none" if reason == "runner" else "declined"
                result = self.mac_result(extra={
                    "TEST_RUNNER_MAC": mode, "TEST_RUNNER_REASON": reason, "TEST_RUNNER_STATUS": "75"})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"verify.sh: test on the Mac refused: {text}; nothing ran on natedev.\n", result.stderr)
                self.assertEqual(len(self.runner_events()), 1)
                self.assertEqual(self.local_runs(), [])
                self.assertEqual(self.routing_record()["target"], "")
                self.assertEqual(self.last_call()["outcome"], "failed")
                self.assertEqual(self.last_call()["status"], 2)
                self.assertEqual(self.last_call()["local_reason"], "")

        with self.subTest(reason="unreachable", run="full"):
            self.clear_observations()
            self.route_waits_through_sleep()
            admission = caller_admission(self, self.root, self.environment)
            admission.configure(remote_decline_wait_seconds=10)
            controls = caller_provider_controls(self, admission)
            self.set_mac_answer("declined", "unreachable", 75)
            process = self.start_verify("test", "sample", "--mac", "why", "--no-cache", extra={
                "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1",
                "TEST_ROUTE_SLEEP_AFTER_RUNNER": "1", "TEST_PAUSE_ROUTING_SLEEP": "1",
            })
            self.wait_for_path(self.runner_state / "routing-sleep", (process,))
            self.assertEqual(len(self.runner_events()), 1)
            refusal = cast(dict[str, object], json.loads((self.runner_state / "placement-refusal.json").read_text()))
            self.assertEqual(refusal, {"reason": "unreachable", "attempt": 1, "target": "mac"})

            self.set_mac_answer("passed", "", 0)
            controls.advance(10)
            (self.runner_state / "continue-sleep").touch()
            result = self.finish_verify(process)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("verify.sh: test on the Mac refused:", result.stderr)
            events = self.runner_events()
            self.assertEqual(len(events), 2)
            files = {event["args"][event["args"].index("--assignment-file") + 1] for event in events}
            self.assertEqual(len(files), 1, files)
            self.assertEqual(self.local_runs(), [])
            self.assertEqual(self.routing_record()["target"], "mac")
            self.assertEqual(self.last_call()["outcome"], "ran")
            self.assertEqual(self.last_call()["status"], 0)
            self.assertEqual(self.last_call()["local_reason"], "")

    def start_verify_while_mac_is_offline(self, *arguments: str) -> tuple[ManagedProcess[str], Path]:
        ssh = self.bin_directory / "ssh"
        reachable = self.runner_state / "mac-reachable"
        _, _, script = ssh.read_text().partition("\n")
        self.write_executable(ssh, r"""#!/bin/sh
if [ ! -f "$TEST_RUNNER_STATE/mac-reachable" ]; then
    printf '%s\n' "$*" >> "$TEST_RUNNER_STATE/failed-ssh-probes"
    exit 255
fi
""" + script)
        steps = Path(self.environment["VERIFY_STEPS_DIR"])
        steps.mkdir(exist_ok=True)
        process = self.start_verify(*arguments, extra={"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})

        def waiting_for_mac() -> bool:
            return any(path.read_text() == "waiting_mac\n" for path in steps.glob("*.state"))

        self.wait_until(waiting_for_mac, "Verify to wait for the Mac", (process,), directory=steps)
        return process, reachable

    def test_eligibility_waits_for_the_mac_before_starting_the_runner(self) -> None:
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "needs macOS", "--no-cache")
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("the Mac cannot be reached (/build:status --probe)", result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac"], "passed_full")
        self.assertEqual(self.last_call()["mac_reason"], "")
        self.assertEqual(self.last_call()["mac_s"], 3.25)
        self.assertEqual(self.routing_record()["target"], "mac")

    def write_backoff(self) -> Path:
        """Mark the Mac as unreachable a short time ago, as a failed probe does."""
        state = Path(self.environment["MAC_TEST_STATE_DIR"])
        state.mkdir(parents=True, exist_ok=True)
        _ = (state / "failed_probe").write_text("failed\n")
        backoff = state / "unreachable_until"
        _ = backoff.write_text(f"{time.time() + 300:.6f}\n")
        return backoff

    def test_backoff_takes_one_fresh_probe_and_a_reached_mac_runs_the_step(self) -> None:
        backoff = self.write_backoff()
        result = self.verify("test", "sample", "--mac", "needs macOS", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mac_test: the Mac is reachable again", result.stderr)
        self.assertFalse(backoff.exists())
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_backoff_waits_after_a_failed_probe_until_the_mac_answers(self) -> None:
        backoff = self.write_backoff()
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "needs macOS", "--no-cache")
        self.assertTrue(backoff.exists())
        failed_probes = (self.runner_state / "failed-ssh-probes").read_text().splitlines()
        self.assertIn(["mac", "true"], [probe.split()[-2:] for probe in failed_probes])
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        write_text_atomic(backoff, "0\n")
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("the Mac cannot be reached (/build:status --probe)", result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac_reason"], "")

    def test_current_eligibility_waits_before_reusing_a_cached_mac_pass(self) -> None:
        passed = self.verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.clear_observations()
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "why")
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        reused = self.finish_verify(process)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertNotIn("the Mac cannot be reached", reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["outcome"], "reused")


if __name__ == "__main__":
    _ = unittest.main()
