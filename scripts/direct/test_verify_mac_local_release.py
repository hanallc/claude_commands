"""Real verify.sh Mac local release with disposable tools."""
from __future__ import annotations

import unittest
import os
from pathlib import Path
import subprocess
from scripts.lib.process_supervisor import launch
from typing import final
from unittest import mock
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class VerifyMacLocalReleaseTests(VerifyMacOffloadFixture):
    def test_renewer_cleanup_keeps_inherited_jobs(self) -> None:
        functions = shell_functions(Path(__file__).with_name("verify.sh"),
                                    "collect_child", "wait_for_token_renewal", "start_token_renewer", "stop_token_renewer")
        for renewal_side_job in (False, True):
            with self.subTest(renewal_side_job=renewal_side_job):
                fifo = self.root / f"renewer-{renewal_side_job}.fifo"
                os.mkfifo(fifo)
                environment = {**self.environment, "TEST_FIRST_NAP": str(
                    self.runner_state / f"first-nap-{renewal_side_job}")}
                script = functions + f'''
set -euo pipefail
exec 3<>"$TEST_RENEWER_FIFO"
TOKEN_HELD=1 TOKEN_RENEW_S=300 TOKEN_RENEWER_PID=""
BOARD_HELPER="" BOARD_DIR="" BOARD_SLOT="" TOKEN_HOLD_S=900
renew_token() {{
    if [[ "$BASHPID" != "${{1:-$$}}" && {'1' if renewal_side_job else '0'} == 1 ]]; then
        command sleep 300 &
        printf '%s\\n' "$!" >&3
    fi
    return 0
}}
sleep() {{
    if [[ ! -f "$TEST_FIRST_NAP" ]]; then
        : > "$TEST_FIRST_NAP"
        return 0
    fi
    printf '%s\\n' "$BASHPID" >&3
    exec env sleep "$@"
}}
export -f sleep
{'true' if renewal_side_job else 'command sleep 300 & other=$!'}
start_token_renewer
{'IFS= read -r other' + ' <&3' if renewal_side_job else 'true'}
IFS= read -r renewal_child <&3
stop_token_renewer
kill -0 "$other"
if kill -0 "$renewal_child" 2>/dev/null; then exit 1; fi
kill "$other"
wait "$other" 2>/dev/null || true
printf 'owned child stopped; inherited job kept\\n'
'''
                with launch(["bash", "-c", script], env={**environment, "TEST_RENEWER_FIFO": str(fifo)},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                    try:
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    except subprocess.TimeoutExpired:
                        self.fail("The token renewer did not stop and return the inherited job status.")
                    self.assertEqual(process.returncode, 0, output + errors)
                    self.assertEqual(output, "owned child stopped; inherited job kept\n")

    def test_local_release_wins_before_another_mac_attempt(self) -> None:
        for released_by_command in (False, True):
            with self.subTest(released_by_command=released_by_command):
                # This test owns a separate fixture for each release variant.
                fixture = set_up_fixture(self.addCleanup, VerifyMacOffloadFixture("runTest"))
                cycle = fixture.routing_fixture()
                process = fixture.start_routing()
                if released_by_command:
                    fixture.release_local_hold()
                else:
                    (Path(fixture.environment["BUILD_HOLD_DIR"]) / "hana").unlink()
                _ = (fixture.runner_state / "continue-sleep").write_text("continue\n")
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
                self.assertEqual(len(fixture.runner_events()), 1)
                self.assertEqual(len(fixture.local_runs()), 1)
                self.assertFalse((Path(fixture.environment["BUILD_HOLD_DIR"]) / "hana").exists())
                fixture.assert_no_pending_calls(cycle)
                self.assertEqual(fixture.routing_record()["target"], "natedev")

    def test_mac_provider_excludes_retry_when_gate_opens_during_hold_read(self) -> None:
        from scripts.build_hold import build_hold
        from scripts.build_queue import placement
        from scripts.build_queue.admission_test_support import caller_admission
        from scripts.build_queue.placement_test_support import placement_request

        _ = self.routing_fixture()
        self.placement_policy["TEST_PROVIDER_ROUTE_POLL_GATES"] = "1"
        refusal = self.runner_state / "placement-refusal.json"
        _ = refusal.write_text('{"attempt": 1, "reason": "busy"}')
        gate = self.runner_state / "continue-sleep"
        read_holds = build_hold.home_holds

        def release_during_hold_read(directory: Path) -> build_hold.HomeHolds:
            holds = read_holds(directory)
            self.assertTrue(holds.in_force)
            (directory / "hana").unlink()
            _ = gate.write_text("continue\n")
            return holds

        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            request = placement_request(admission)
            key = admission.server.host_evidence_key(request, request.constraints.candidates[0].destination)
            admission.server.host_requests[key] = request
            with mock.patch.object(build_hold, "home_holds", side_effect=release_during_hold_read):
                evidence = admission.server.host_probe(key)

        assert isinstance(evidence, placement.FreshHostEvidence), evidence
        self.assertEqual(evidence.eligibility, placement.TemporaryExclusion("busy"))


if __name__ == "__main__":
    _ = unittest.main()
