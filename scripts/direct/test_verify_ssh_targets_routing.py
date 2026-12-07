"""Check SSH routing with private verification processes."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.aws_target.gate_pin import UNPINNED, Pinned
from scripts.build_queue import execution_identity
from scripts.direct.verify_dev_features_test_support import add_dev_features
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_mac_offload_test_support import CargoMetadata
from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_records import GIB, HeadAdmissionStatus
from scripts.direct.verify_ssh_targets_test_support import VerifySshTargetsFixture
from scripts.mac_test import claim_state, mac_test
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.lib import process_start
from scripts.lib.helper_tree_test_support import copy_helpers


class VerifySshRoutingTests(VerifySshTargetsFixture):
    def test_failed_mac_reservation_keeps_its_episode_for_local_fallback(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        _ = self.hold_memory()
        wrapper = self.root / "reserve-refusal.py"
        self.write_executable(wrapper, r'''
import json
import os
from pathlib import Path
import sys

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.build_queue import admission_protocol as wire
''' + support.BUILD_TARGETS_STATUS + r'''

def main() -> object:
    if sys.argv[1] == "reserve":
        assigned = wire.parse_reply(Path(sys.argv[sys.argv.index("--assignment-file") + 1]).read_text())
        assert isinstance(assigned, wire.Assignment)
        assignment = assigned.assignment
        with (Path(os.environ["TEST_RUNNER_STATE"]) / "refused-assignments.jsonl").open("a") as output:
            output.write(json.dumps({"episode": assignment.episode, "since": assignment.since}) + "\n")
        Path(os.environ["BUILDLOG_MEMINFO"]).write_text("MemAvailable: 67108864 kB\n")
        return 1
    return build_targets_status()

if __name__ == "__main__":
    raise SystemExit(main())
''')
        result = self.verify("test", "sample", "--no-cache", extra={"BUILD_TARGETS_SCRIPT": str(wrapper)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        snapshots = [cast(dict[str, object], json.loads(line))
                     for line in (self.runner_state / "refused-assignments.jsonl").read_text().splitlines()]
        self.assertTrue(snapshots)
        with self.admission.loop_turn():
            local = [saved.assignment for saved in self.admission.server.assignments.values()
                     if saved.assignment.destination.provider == "local"]
        self.assertTrue(local)
        self.assertTrue(all((snapshot["episode"], snapshot["since"]) == (local[0].episode, local[0].since)
                            for snapshot in snapshots), snapshots)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(len(self.local_runs()), 1)

        self.clear_observations()
        history = self.admission.history()
        pinned = self.verify("test", "sample", "--no-cache", "--target", "mac",
                             extra={"BUILD_TARGETS_SCRIPT": str(wrapper)})
        self.assertNotEqual(pinned.returncode, 0, pinned.stdout + pinned.stderr)
        self.assertIn("target mac refused: state", pinned.stderr)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), history)

    def test_saved_reservation_survives_a_lost_reserve_response(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        wrapper = self.root / "reserve-response-loss.py"
        self.write_executable(wrapper, r'''
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import time
from unittest import mock
source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib import process_start
''' + support.BUILD_TARGETS_STATUS + r'''

def main() -> object:
    root = Path(os.environ["TEST_RUNNER_STATE"])
    recovering = sys.argv[1] == "recover-reservation"
    observations = root / "recovery-observations.jsonl"
    with ExitStack() as patches:
        observations_seen = len(observations.read_text().splitlines()) if observations.exists() else 0
        if recovering and observations_seen < int(os.environ.get("TEST_RECOVERY_UNKNOWN_READS", "0")):
            owner = int(sys.argv[sys.argv.index("--pid") + 1])
            original_start = process_start.process_start
            def owner_start(pid):
                return process_start.Unreadable("the private owner reading is unavailable") if pid == owner else original_start(pid)
            patches.enter_context(mock.patch.object(process_start, "process_start", side_effect=owner_start))
        status = build_targets_status()
    if recovering:
        identity_file = Path(sys.argv[sys.argv.index("--claim-identity-file") + 1])
        with observations.open("a") as output:
            output.write(json.dumps({"status": status, "identity": identity_file.read_text(),
                                     "at": time.monotonic()}) + "\n")
    if sys.argv[1] == "reserve" and status == 0:
        marker = root / "saved-reserve.json"
        if not marker.exists():
            assignment_file = Path(sys.argv[sys.argv.index("--assignment-file") + 1])
            identity_file = Path(sys.argv[sys.argv.index("--claim-identity-file") + 1])
            marker.write_text(json.dumps({"assignment": assignment_file.read_text(),
                                         "identity": identity_file.read_text()}))
            return 1
    return status

if __name__ == "__main__":
    raise SystemExit(main())
''')
        # The 3-read case checks the recovery retry loop and its poll spacing; the 0-read case recovers at once.
        for unknown_reads, poll_seconds in ((0, "0.05"), (3, "0.25")):
            with self.subTest(unknown_reads=unknown_reads, poll_seconds=poll_seconds):
                self.clear_observations()
                for name in ("saved-reserve.json", "recovery-observations.jsonl", "ssh-events.jsonl"):
                    (self.runner_state / name).unlink(missing_ok=True)
                failures: list[wire.ClaimFailure] = []
                previous = self.admission.server.handle_request

                def observe(request: wire.Request,
                            connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
                    if isinstance(request, wire.ClaimFailure):
                        failures.append(request)
                    return previous(request, connection)

                with mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
                    result = self.verify("test", "sample", "--no-cache", extra={
                        "BUILD_TARGETS_SCRIPT": str(wrapper),
                        "TEST_RECOVERY_UNKNOWN_READS": str(unknown_reads),
                        "BUILD_TARGETS_POLL_S": poll_seconds})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(failures, [])
                recovery = [cast(dict[str, object], json.loads(line)) for line in
                            (self.runner_state / "recovery-observations.jsonl").read_text().splitlines()]
                self.assertEqual([row["status"] for row in recovery], [78] * unknown_reads + [0])
                if unknown_reads == 3:
                    for earlier, later in zip(recovery, recovery[1:]):
                        self.assertGreaterEqual(cast(float, later["at"]) - cast(float, earlier["at"]),
                                                float(poll_seconds), recovery)
                saved = cast(dict[str, str], json.loads((self.runner_state / "saved-reserve.json").read_text()))
                self.assertTrue(all(row["identity"] == saved["identity"] for row in recovery))
                assigned = wire.parse_reply(saved["assignment"])
                self.assertIsInstance(assigned, wire.Assignment)
                assert isinstance(assigned, wire.Assignment)
                identity = saved["identity"].split("\t")
                self.assertEqual(tuple(identity[1:3]), (assigned.assignment.episode, assigned.assignment.attempt))
                self.assertEqual(self.local_runs(), [])
                self.assertEqual(sum("run" in event["actions"] for event in self.ssh_events()), 1)
                with self.admission.loop_turn():
                    attempts = [attempt.assignment.attempt for attempt in self.admission.server.assignments.values()
                                if attempt.assignment.episode == assigned.assignment.episode]
                self.assertEqual(attempts, [assigned.assignment.attempt])

    def test_mac_backoff_table_runs_locally_without_a_remote_attempt(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        state = Path(self.environment["MAC_TEST_STATE_DIR"])
        state.mkdir(parents=True, exist_ok=True)
        _ = (state / "unreachable_until").write_text(str(10**12))
        result = self.verify("test", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.local_runs()), 1)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(self.routing_record()["target"], "natedev")

    def test_excluded_linux_target_does_not_record_a_mac_decline(self) -> None:
        self.configure("natedev,mac,linux")
        self.enable_mac()
        self.write_executable(self.bin_directory / "ssh", '''#!/bin/sh
case "$*" in *fake-linux*) exit 255 ;; esac
printf 'free_gib=1000\\nhost=test-mac\\nrc=0\\n'
''')
        result = self.verify("test", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(self.last_call()["mac"], "")
        self.assertEqual(self.last_call()["mac_reason"], "")
        self.assertEqual(len(self.local_runs()), 1)

    def test_free_mac_target_takes_a_queued_test_without_a_local_hold(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        _ = self.hold_memory()
        result = self.verify("test", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        event, = self.ssh_events()
        self.assertEqual(event["target"], "mac")
        self.assertTrue(event["reserved"])
        self.assertTrue(event["same_path"])
        self.assertGreater(event["owner"], 0)
        self.assertEqual(event["slot"], 1)
        self.assertEqual(event["result_type"], "PassedOnMac")
        self.assertEqual(event["memory_reservation"], "")
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_mac_slot_takes_a_queued_check_without_a_local_hold(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        _ = self.hold_memory()
        result = self.verify("check", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        event, = self.ssh_events()
        self.assertEqual(event["target"], "mac")
        self.assertTrue(event["reserved"])
        self.assertTrue(event["same_path"])
        self.assertEqual(event["memory_reservation"], "")
        self.assertEqual(event["actions"][:4], ["claim:0", "probe", "source-copy", "run"])
        self.assertFalse(any(row["args"][:1] == ["check"] for row in self.cargo_events()))
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_pinned_linux_ssh_refuses_test_and_check_without_contact(self) -> None:
        self.configure("natedev,linux")
        for kind in ("test", "check"):
            with self.subTest(kind=kind):
                result = self.verify(kind, "sample", "--target", "linux")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("target linux refused: target does not permit this command", result.stderr)
                self.assertEqual(self.ssh_events(), [])
                self.assertEqual(self.local_runs(), [])

    def test_held_local_target_does_not_block_mac_check(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        _ = self.routing_fixture()
        result = self.verify("check", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        event, = self.ssh_events()
        self.assertEqual(event["target"], "mac")
        self.assertIn("run", event["actions"])
        self.assertFalse(any(event["args"][:1] == ["check"] for event in self.cargo_events()))
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_pinned_mac_test_skips_free_natedev_and_its_admission(self) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        result = self.verify("test", "sample", "--target", "mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        event, = self.ssh_events()
        self.assertEqual((event["target"], event["pinned"]), ("mac", "mac"))
        self.assertFalse(event["token_held"])
        self.assertEqual(event["memory_reservation"], "")
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), [])
        self.assertEqual(self.routing_record()["target"], "mac")
        self.assertTrue(self.attempts()[0]["pinned"])

    def test_pinned_remote_step_records_the_target_host_and_selection(self) -> None:
        from scripts.buildlog import record, store

        self.configure("natedev,linux")
        with self.admission.loop_turn(), \
             mock.patch.dict(os.environ, {**self.environment, "BUILDLOG_TARGET": "linux",
                                         "BUILDLOG_PINNED_TARGET": "linux"}, clear=True), \
             mock.patch.object(store, "host_name", return_value="linux-build"), \
             mock.patch.object(os, "getcwd", return_value=str(self.root)):
            record.step(["0", "100", "101", "0", "", "", "cargo", "nextest", "run"])
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog/linux-build").glob("*.jsonl")
                for line in path.read_text().splitlines()]
        step, = [row for row in rows if row["kind"] == "step"]
        self.assertEqual((step["target"], step["host"], step["pinned"]), ("linux", "linux-build", True))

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
        self.assertIn("target mac refused: state", result.stderr)
        self.assertIn("not running on the mac (state)", result.stdout + result.stderr)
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

    def test_pinned_hana_command_admission_refusal_prints_one_cause(self) -> None:
        self.configure("natedev,linux")
        settings = self.root / "hana_aws.conf"
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace("settings.linux=linux_target.conf", "settings.linux=hana_aws.conf"))
        _ = write_config_fixture(registry, "enabled.linux=on\nlanes.linux.hana=1\n")
        _ = write_config_fixture(settings,
            "execution_transport=hana-control\nhost=fake-hana\n"
            + "repository_identity=https://example.com/team/hana\nkinds=check,lint\n", template="hana_aws")
        helper = self.root / "hana-targets.py"
        self.write_executable(helper, r'''
import os
from pathlib import Path
import sys

source = Path(os.environ["TEST_SOURCE_REPO"])
arguments = sys.argv[1:]
''' + support.BUILD_TARGETS_STATUS + r'''
from unittest import mock
from scripts.aws_target import hana_placement

transport = hana_placement.HanaControlTransport(Path(os.environ["TEST_HANA_SETTINGS"]), "fake-hana")
with mock.patch.object(hana_placement, "validate_assignment", return_value=transport):
    raise SystemExit(build_targets_status())
''')
        self.write_executable(self.runner, r'''
import os
from pathlib import Path
import sys

cause = os.environ["TEST_GUEST_REFUSAL"]
with (Path(os.environ["TEST_RUNNER_STATE"]) / "command-attempts").open("a") as attempts:
    attempts.write("attempt\n")
Path(sys.argv[sys.argv.index("--result") + 1]).write_text(
    f"outcome=hana_command_admission_refused\ntarget=linux\nreason={cause}\nseconds=0\n")
raise SystemExit(75)
''')
        attempts = self.runner_state / "command-attempts"
        for cause in ("The data mount and a fresh permit are required",
                      "Hana command admission is disabled on the guest"):
            with self.subTest(cause=cause):
                attempts.unlink(missing_ok=True)
                result = self.verify("check", "sample", "--target", "linux", extra={
                    "TEST_GUEST_REFUSAL": cause, "BUILD_TARGETS_SCRIPT": str(helper),
                    "TEST_HANA_SETTINGS": str(settings)})
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertEqual([line for line in output.splitlines() if "target linux refused:" in line],
                                 [f"verify.sh: target linux refused: {cause}"], output)
                self.assertEqual(output.count(cause), 1)
                self.assertEqual(attempts.read_text().splitlines(), ["attempt"])
                self.assertEqual(self.local_runs(), [])

    def configure_hana_gpu(self) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
            + "pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n"
            + "settings.hana-gpu=cloud_gate.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        _ = (self.root / "cloud_gate.conf").write_text(
            "execution_transport=hana-gpu\n"
            + "hana_gpu_repository=https://example.com/team/hana\n"
            + "test_machines=g6.2xlarge gpu 8\n"
            + 'machines=c7a.4xlarge cpu 16\n'
            + "# range: 1..60\napi_timeout_s=3\n")
        account = self.target_state("aws")
        account.mkdir(parents=True, exist_ok=True)
        _ = (account / "gate-deployment.json").write_text(
            '{"gpu_instance_types":["g6.2xlarge"],"instance_types":["c7a.4xlarge"]}')

    def test_pinned_gpu_omits_workspace_dev_features_only_for_test(self) -> None:
        self.configure_hana_gpu()
        add_dev_features(self.root, '["hana/dynamic_linking"]')
        _ = Path(self.environment["LINT_CONFIG_READER"]).write_text("lint_config_enabled() { return 0; }\n")
        requests: list[wire.PlacementRequest] = []
        reason = "The fixture closed placement before launch"
        previous = self.admission.server.handle_request

        def close_placement(request: wire.Request,
                            connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                            ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                requests.append(request)
                if request.constraints.selection == placement.PinnedHost("hana-gpu"):
                    return [wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                        placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason))]
            return previous(request, connection)

        with mock.patch.object(self.admission.server, "handle_request", side_effect=close_placement):
            result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu",
                                 "--box-type", "g6.2xlarge", "--region", "us-east-1")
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
        self.assertEqual(request.constraints.hana_gpu_region, Pinned("us-east-1"))
        self.assertEqual(check_request.constraints.hana_gpu_region, UNPINNED)
        candidate, = request.constraints.candidates
        self.assertEqual(candidate.destination.target, "hana-gpu")
        self.assertIsInstance(candidate.eligibility, placement.AllowedHost)
        self.assertEqual(lint.returncode, 2, lint.stdout + lint.stderr)
        self.assertFalse(any(event["args"][:2] == ["mend", "--all-targets"] for event in self.cargo_events()))
        self.assertEqual(output.count(f"verify.sh: target hana-gpu refused: {reason}\n"), 1, output)
        self.assertEqual(self.local_runs(), [])

    def test_pinned_gpu_prints_the_cost_from_its_ledger(self) -> None:
        self.configure_hana_gpu()
        self.add_hana_binary()
        _ = self.hold_memory()
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        self.write_executable(self.bin_directory / "aws", "raise AssertionError('The fixture must not call AWS')\n")
        self.write_executable(self.bin_directory / "vulkaninfo", "print('deviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU')\n")
        self.write_executable(self.bin_directory / "guest-cargo", '''
import json
import os

names = ("TERM_PROGRAM", "HANA_FIXTURE_SELECTION")
print("fixture guest environment: " + json.dumps({name: os.environ.get(name) for name in names}))
''')
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted='HEAD^{tree}'
        if has "$@"; then printf '%s\\nfixed-tree\\n' "$PACKAGE_ROOT"; exit 0; fi
    fi
    wanted='HEAD^{tree}'"""))
        helper = self.root / "gpu-targets.py"
        self.write_executable(helper, r'''
from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import mock

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.aws_target import ledger
from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
from scripts.build_queue.step_estimator import gpu_trial_root
from scripts.build_targets import target_config
from scripts.copies import copies
''' + support.BUILD_TARGETS_STATUS + r'''

now = 1768480200
command = sys.argv[1]
if command == "run-hana-gpu":
    assignment_file = Path(sys.argv[sys.argv.index("--assignment-file") + 1])
    saved = wire.parse_reply(assignment_file.read_text())
    assert isinstance(saved, wire.Assignment)
    assignment = saved.assignment
    trial = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
    case = os.environ["TEST_GPU_COST_CASE"]
    states = {"estimate": ledger.GateRunning("i-fixture"), "no box": ledger.GateAbsent(now - 1800)}
    state = states.get(case, ledger.GateTerminated(now - 900, "i-fixture"))
    booking = ledger.GateReservation("fixture-attempt", now - 1800, now + 3600,
        Decimal("2.40"), Decimal("0.07"), state=state, instance_type="g6.2xlarge",
        rate=ledger.BoxRate(Decimal("1.20"), ledger.SAVED_SPOT_PRICE), region="eu-west-3",
        booked_allowance=ledger.GateAllowance(Decimal("0.05"), "fixture"), mode="gpu-size-trial",
        trial=ledger.GateTrialBudget(trial, Decimal("4")), root_gib=80)
    bookings = [booking]
    if case in ("reserved only", "reserved and launched"):
        reserved = replace(booking, attempt="fixture-reservation", state=ledger.GateLaunchPending(),
                           instance_type="g4dn.2xlarge", region="us-east-1")
        bookings = [reserved] if case == "reserved only" else [reserved, booking]
        boxes = gpu_trial_root() / trial / "boxes"
        for row in bookings:
            box = boxes / row.instance_type
            box.mkdir(parents=True)
            (box / "request.json").write_text(json.dumps({"attempt": row.attempt}))
            if isinstance(row.state, ledger.GateTerminated):
                (box / "launch.json").write_text(json.dumps({"region": row.region, "zone": row.region + "a"}))
    with book.transaction() as evidence:
        evidence.gate_reservations[:] = bookings
    if case == "unreadable":
        book.path.write_text("{")
    result = Path(sys.argv[sys.argv.index("--result-file") + 1])
    status = {"estimate": 100, "unreadable": 100, "compiler signal": 101}.get(case, 0)
    arguments = sys.argv[sys.argv.index("--") + 1:]
    print("fixture GPU step result: " + " ".join(arguments[:3]), flush=True)
    if case in ("final", "test environment") and arguments[:3] == ["cargo", "nextest", "run"]:
        from scripts.aws_target import gpu_size_trial

        def run_guest(repo, commit, request, *, launch):
            tools = Path(os.environ["PACKAGE_ROOT"]) / "bin"
            with TemporaryDirectory(dir=os.environ["TEST_RUNNER_STATE"]) as directory:
                guest_environment = {"PATH": os.environ["PATH"], "GPU_TRIAL_CARGO": str(tools / "guest-cargo")}
                manifest = {"commit": commit, "tree": "fixture-tree", "hana_nextest": request.fields()}
                guest = gpu_size_trial.run_hana_nextest(Path(directory), repo, manifest,
                    {"attempt": launch.trial, "progress_seconds": 1}, guest_environment, steps={})
            return gpu_size_trial.HanaGpuNextestResult(launch.trial, commit, "fixture-tree",
                guest["exit_code"], guest["stdout"], guest["stderr"])

        def authorize(request):
            return wire.FirstAuthorization(request.assignment, request.claim)

        def settle(report):
            return wire.DispatchStatus(report.assignment, placement.ClosedAssignment("completed"),
                                       placement.PermissionConsumed(0))

        with (mock.patch.object(gpu_size_trial, "run_nextest", new=run_guest),
              mock.patch.object(copies, "capture_source", return_value="fixture-commit"),
              mock.patch.object(admission_client, "consume_permission", new=authorize),
              mock.patch.object(admission_client, "report_execution", new=settle)):
            raise SystemExit(build_targets_status())
    if case in ("no box", "reserved only"):
        result.write_text("outcome=declined\nreason=The fixture found no Spot capacity\n")
        status = 125
    else:
        result.write_text(f"outcome={'failed' if status else 'passed'}\nseconds=1\n")
    if case == "compiler signal":
        print("process didn't exit successfully: `rustc` (signal: 9, SIGKILL: kill)", file=sys.stderr, flush=True)
    raise SystemExit(status)
if command == "hana-gpu-cost":
    with mock.patch("time.time", return_value=now):
        raise SystemExit(build_targets_status())
raise SystemExit(build_targets_status())
''')
        test = ("test", "sample", "--test", "shader_variants")
        cases = (
            ("final", ("final",), 0, Decimal("0.35"), 15,
             ("cargo check --workspace", "cargo nextest run")),
            ("test environment", ("test",), 0, Decimal("0.35"), 15, ("cargo nextest run",)),
            ("build", ("build", "sample"), 0, Decimal("0.35"), 15, ("cargo build --workspace",)),
            ("estimate", test, 100, Decimal("0.67"), 30, ("cargo nextest run",)),
            ("no box", test, 2, Decimal(0), 0, ("cargo nextest run",)),
            ("reserved only", test, 2, Decimal(0), 0, ("cargo nextest run",)),
            ("reserved and launched", test, 0, Decimal("0.35"), 15, ("cargo nextest run",)),
            ("compiler signal", ("lint",), 101, Decimal("0.35"), 15, ("cargo clippy --workspace",)),
            ("unreadable", test, 100, Decimal(0), 0, ("cargo nextest run",)),
        )
        prefix = "verify.sh: hana-gpu cost: "
        result_prefix = "fixture GPU step result: "
        for case, arguments, status, usd, minutes, commands in cases:
            with self.subTest(case=case):
                if case == "compiler signal":
                    self.clear_observations()
                    _ = Path(self.environment["LINT_CONFIG_READER"]).write_text(
                        'lint_config_enabled() { [[ "$1" == clippy ]]; }\n'
                        + 'lint_config_skip_notice() { :; }\n'
                        + '_lint_config_raw() { echo 1; }\n')
                result = self.verify(*arguments, "--target", "hana-gpu", "--no-cache",
                    extra={"BUILD_TARGETS_SCRIPT": str(helper), "TEST_GPU_COST_CASE": case,
                           "TERM_PROGRAM": "caller", "HANA_FIXTURE_SELECTION": "selected value = fixture"})
                output = result.stdout + result.stderr
                if case == "compiler signal":
                    self.assertIn("signal: 9, SIGKILL", output)
                    repairs = [event["args"] for event in self.cargo_events() if "--fix" in event["args"]]
                    self.assertEqual(repairs, [], output)
                self.assertEqual(result.returncode, status, output)
                self.assertNotIn("waiting for memory", output)
                self.assertFalse(any(event["args"][:1] in (["check"], ["build"]) for event in self.cargo_events()))
                self.assertEqual(self.local_runs(), [])
                if case in ("final", "test environment"):
                    env_prefix = "fixture guest environment: "
                    guest_environment = [cast(object, json.loads(line.removeprefix(env_prefix)))
                                         for line in output.splitlines() if line.startswith(env_prefix)]
                    self.assertEqual(guest_environment,
                                     [{"TERM_PROGRAM": "verify", "HANA_FIXTURE_SELECTION": "selected value = fixture"}],
                                     output)
                lines = [line for line in output.splitlines() if line.startswith((prefix, result_prefix))]
                self.assertEqual(len(lines), 2 * len(commands), output)
                for command, response, line in zip(commands, lines[::2], lines[1::2], strict=True):
                    self.assertEqual(response, result_prefix + command)
                    if case in ("no box", "reserved only"):
                        self.assertEqual(line, prefix + "0 USD, no box launched")
                    elif case == "unreadable":
                        self.assertRegex(line, r"^verify\.sh: hana-gpu cost: unknown \(.+\)$")
                    else:
                        self.assertTrue(line.startswith(prefix), output)
                        amount, detail = line.removeprefix(prefix).split(" USD, ")
                        self.assertEqual(Decimal(amount), usd)
                        basis = "estimate" if case == "estimate" else "final"
                        self.assertRegex(detail, rf"^g6\.2xlarge in eu-west-3, {minutes}(?:\.0+)? min box time \({basis}\)$")

    def add_hana_binary(self) -> None:
        metadata = cast(CargoMetadata, json.loads(self.environment["TEST_METADATA"]))
        metadata["packages"][0]["targets"].append(
            {"name": "sample", "kind": ["bin"], "test": True, "src_path": str(self.root / "src/main.rs")})
        self.environment["TEST_METADATA"] = json.dumps({**metadata, "target_directory": str(self.root / "target")})

    def gpu_lint_fixture(self) -> tuple[Path, Path]:
        self.configure_hana_gpu()
        self.add_hana_binary()
        # The fixture service and Verify use different home directories.
        state = str(self.target_state("hana-gpu").parent)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": state})))
        self.environment["BUILD_TARGETS_STATE_DIR"] = state
        self.admission.configure(**{"waiting_pass_seconds": 1, "running_pass_seconds": 0.25,
                                    "program_first_peak_gib.test-affected": 4})
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted='HEAD^{tree}'
        if has "$@"; then printf '%s\\nfixed-tree\\n' "$PACKAGE_ROOT"; exit 0; fi
    fi
    wanted='HEAD^{tree}'"""))
        _ = Path(self.environment["LINT_CONFIG_READER"]).write_text(
            "lint_config_enabled() { return 0; }\n_lint_config_raw() { echo 1; }\n")
        proof = self.runner_state / "gpu-lint"
        self.environment["TEST_CARGO_LINT_PROOF"] = "1"
        cargo = self.bin_directory / "cargo-python"
        _ = cargo.write_text(cargo.read_text().replace("arguments = sys.argv[1:]", r'''
arguments = sys.argv[1:]
if arguments[:1] in (["mend"], ["clippy"]) and "--version" not in arguments:
    assert os.environ.get("BUILDLOG_RESERVED_STEP"), "Cargo needs a reservation"
    state = Path(os.environ["TEST_RUNNER_STATE"])
    with (state / "gpu-lint").open("a") as proof:
        print("local", arguments[0], "--fix" in arguments, file=proof)
    if "--fix" in arguments:
        (Path(os.environ["PACKAGE_ROOT"]) / (arguments[0] + "-repair")).touch()
'''))
        helper = self.root / "gpu-lint-targets.py"
        self.write_executable(helper, r'''
import os
from pathlib import Path
import sys
from unittest import mock

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.aws_target import gpu_size_trial
from scripts.copies import copies
from scripts.production.gate import BuildHoldWait
''' + support.BUILD_TARGETS_STATUS + r'''
state = Path(os.environ["TEST_RUNNER_STATE"])

def capture(repo):
    return ",".join(tool for tool in ("mend", "clippy") if (repo / (tool + "-repair")).exists())

def judge(repo, commit, request, *, launch):
    with gpu_size_trial.preparation_place(repo, repo, BuildHoldWait()):
        pass
    launch.before_service()
    with (state / "gpu-lint").open("a") as proof:
        verb = request.step.verb if isinstance(request.step, gpu_size_trial.CargoStep) else "nextest"
        print("box", verb, commit, file=proof)
    code = 101 if verb == "clippy" and commit == "mend" else 0
    return gpu_size_trial.HanaGpuNextestResult(launch.trial, commit, "fixture-tree", code, "", "")

with mock.patch.object(copies, "capture_source", new=capture), mock.patch.object(gpu_size_trial, "run_nextest", new=judge):
    raise SystemExit(build_targets_status())
''')
        from scripts.aws_target.hana_placement_adapter import gpu_command_generation
        from scripts.build_queue.admission_test_support import caller_provider_controls, private_provider_evidence

        providers = caller_provider_controls(self, self.admission)
        provider = self.admission.server.host_probe

        def read_host(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.target != "hana-gpu":
                return provider(key)
            evidence = private_provider_evidence(self.admission, key, providers.claim_paths("hana-gpu"))
            return replace(evidence, generation=gpu_command_generation(key.command), eligibility=placement.AllowedHost())

        _ = self.enterContext(mock.patch.object(self.admission.server, "host_probe", side_effect=read_host))
        return helper, proof

    def test_hana_gpu_lint_repair_and_judgment_skip_the_memory_line(self) -> None:
        helper, proof = self.gpu_lint_fixture()
        _ = self.admission.occupy_host()
        self.admission.free(32 * GIB)
        self.admission.hold_starts()
        previous = self.admission.server.handle_request
        local_admissions: list[tuple[wire.AdmitRequest, bool, list[wire.Reply]]] = []

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest) and request.constraints.selection != placement.PinnedHost("hana-gpu"):
                return [wire.Refused("A Hana GPU run entered the natedev line")]
            replies = previous(request, connection)
            if isinstance(request, wire.AdmitRequest):
                holds_claim = any(isinstance(saved.holder, placement.ClaimHolderIdentity)
                                  and (saved.holder.pid, saved.holder.start_time) == (request.owner.pid, request.owner.start_time)
                                  and isinstance(saved.permission, placement.PermissionConsumed)
                                  for saved in self.admission.server.assignments.values())
                local_admissions.append((request, holds_claim, replies))
            return replies

        for args, expected in (
            (("lint", "--check"), ["local mend False", "box clippy "]),
            (("lint",), ["local mend True", "box clippy mend", "local clippy True", "box clippy mend,clippy"]),
            (("test", "sample"), ["box nextest "]),
            (("build", "sample"), ["box build "]),
            (("final",), ["box check ", "box nextest "]),
        ):
            with self.subTest(args=args), mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
                proof.unlink(missing_ok=True)
                for tool in ("mend", "clippy"):
                    (self.root / (tool + "-repair")).unlink(missing_ok=True)
                local_admissions.clear()
                result = self.verify(*args, "--target", "hana-gpu", "--no-cache",
                                     extra={"BUILD_TARGETS_SCRIPT": str(helper)})
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(proof.read_text().splitlines(), expected)
                self.assertEqual(len({request.owner for request, _, _ in local_admissions}), len(expected))
                self.assertTrue(all(holds_claim for _, holds_claim, _ in local_admissions))
                self.assertFalse(any(isinstance(reply, wire.Wait) for _, _, replies in local_admissions for reply in replies))
                self.assertNotIn("waiting for memory", output)

        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.hana-gpu=off\n")
        proof.unlink(missing_ok=True)
        local_admissions.clear()
        with mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
            result = self.verify("lint", "--target", "hana-gpu", "--no-cache",
                                 extra={"BUILD_TARGETS_SCRIPT": str(helper)})
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("cloud gates are off", output)
        self.assertFalse(proof.exists())
        self.assertEqual(local_admissions, [])

    def test_hana_gpu_local_lint_waits_for_its_cargo_folder(self) -> None:
        from scripts.build_queue.placement_test_support import local_candidate, placement_request

        helper, proof = self.gpu_lint_fixture()
        directory = self.root / "shared-target"
        folder = placement.CargoFolder(directory)
        initial = placement_request(self.admission)
        local = replace(initial, constraints=replace(initial.constraints,
            candidates=(local_candidate(self.admission),), cargo_folder=folder),
            prerequisite=placement.TokenNotRequired())
        with self.admission.loop_turn():
            holder, = self.admission.connect(local).replies()
        assert isinstance(holder, wire.LocalPlacementGranted), holder
        process = self.start_verify("lint", "--check", "--target", "hana-gpu", "--no-cache",
            extra={"BUILD_TARGETS_SCRIPT": str(helper), "CARGO_TARGET_DIR": str(directory)})

        def waits_for_folder() -> bool:
            with self.admission.loop_turn():
                for waiting in self.admission.server.waiters.values():
                    reply = waiting.last_reply
                    if isinstance(reply, wire.Wait):
                        cause = reply.reason.cause if isinstance(reply.reason, HeadAdmissionStatus) else reply.reason
                        if isinstance(cause, placement.CargoFolderWait):
                            return True
                return False

        try:
            self.wait_until(lambda: waits_for_folder() or proof.exists() or process.poll() is not None,
                            "local lint admission", directory=self.admission.state_dir)
            self.assertTrue(waits_for_folder(), "Local lint did not wait for its occupied Cargo folder")
            self.assertFalse(proof.exists())
        finally:
            self.admission.release(holder.grant)
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(proof.read_text().splitlines(), ["local mend False", "box clippy "])

    def test_pinned_gpu_sends_the_joined_filter_to_the_box(self) -> None:
        self.configure_hana_gpu()
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        with (self.root / "build_targets.conf").open("a") as settings:
            _ = settings.write("gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac natedev hana-gpu\n")
        self.write_executable(self.bin_directory / "aws", "raise AssertionError('The fixture must not call AWS')\n")
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted='HEAD^{tree}'"""))
        helper = self.root / "gpu-targets.py"
        self.write_executable(helper, r'''
import json
import os
from pathlib import Path
import sys

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.aws_target import gpu_size_trial
''' + support.BUILD_TARGETS_STATUS + r'''
if sys.argv[1] == "run-hana-gpu":
    words = sys.argv[sys.argv.index("--") + 1:]
    with (Path(os.environ["TEST_RUNNER_STATE"]) / "gpu-commands.jsonl").open("a") as commands:
        print(json.dumps(words), file=commands)
    kind = sys.argv[sys.argv.index("--kind") + 1]
    if kind == "test":
        assert words[:2] in (["env", "HANA_GPU_TEST_MODE=only"], ["env", "HANA_GPU_TEST_MODE=none"]), words
        cargo = words[2:]
        assert cargo[:3] == ["cargo", "nextest", "run"], cargo
        gpu_size_trial.check_nextest_pass("", "warning: no tests to run\n", cargo[3:])
    else:
        assert kind == "check" and words[:2] == ["cargo", "check"], words
    Path(sys.argv[sys.argv.index("--result-file") + 1]).write_text("outcome=passed\nseconds=1\n")
    raise SystemExit(0)
raise SystemExit(build_targets_status())
''')
        requests: list[wire.PlacementRequest] = []
        previous = self.admission.server.handle_request

        def record_placement(request: wire.Request,
                             connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                             ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                requests.append(request)
            return previous(request, connection)

        commands_path = self.runner_state / "gpu-commands.jsonl"
        for invocation, mode, expected_filter in (
            (("test", "sample"), "only", "package(sample) & (group(=gpu) | group(/^gpu-/))"),
            (("test", "sample"), "none", "package(sample) & not (group(=gpu) | group(/^gpu-/))"),
            (("final",), "none", "not (group(=gpu) | group(/^gpu-/))"),
        ):
            with self.subTest(invocation=invocation, mode=mode):
                requests.clear()
                commands_path.unlink(missing_ok=True)
                with mock.patch.object(self.admission.server, "handle_request", side_effect=record_placement):
                    result = self.verify(*invocation, "--gpu-tests", mode, "--target", "hana-gpu",
                                         extra={"BUILD_TARGETS_SCRIPT": str(helper)})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                commands = [tuple(cast(list[str], json.loads(line))) for line in commands_path.read_text().splitlines()]
                queued = [request.constraints.command for request in requests
                          if request.constraints.selection == placement.PinnedHost("hana-gpu")]
                self.assertEqual(list(dict.fromkeys(queued)), commands)
                self.assertEqual(len(commands), 2 if invocation[0] == "final" else 1)
                self.assertEqual(commands[-1][:2], ("env", f"HANA_GPU_TEST_MODE={mode}"))
                arguments = commands[-1][5:]
                expression = arguments.index("-E")
                self.assertEqual(arguments[expression + 1], expected_filter)
                self.assertIn("--no-tests=warn", arguments)

    def test_pinned_gpu_prints_the_placement_exclusion_once(self) -> None:
        self.configure_hana_gpu()
        settings = self.root / "cloud_gate.conf"
        _ = settings.write_text(settings.read_text().replace("team/hana", "team/other"))
        previous = self.admission.server.handle_request

        def block_wait_cleanup(request: wire.Request,
                               connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                               ) -> list[wire.Reply]:
            replies = previous(request, connection)
            if isinstance(request, wire.PlacementRequest) and any(
                    isinstance(reply, wire.DispatchStatus) for reply in replies):
                reply_path, = (self.root / "tmp").glob("verify*/placement-reply")
                reply_path.with_name(f"placement-{request.episode}.json.wait").mkdir()
            return replies

        for cleanup_error in (False, True):
            with self.subTest(cleanup_error=cleanup_error):
                handler = block_wait_cleanup if cleanup_error else previous
                with mock.patch.object(self.admission.server, "handle_request", side_effect=handler):
                    result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu")
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertEqual([line for line in output.splitlines() if line.startswith("verify.sh: target hana-gpu refused:")],
                                 ["verify.sh: target hana-gpu refused: This target requires the Hana repository"], output)
                if cleanup_error:
                    self.assertRegex(result.stderr, r"(?m)^\[Errno 21\] Is a directory: .*placement-.+-step-1\.json\.wait'")
                self.assertEqual(self.local_runs(), [])

    def test_pinned_gpu_prints_the_service_error_once(self) -> None:
        self.configure_hana_gpu()
        reason = "The fixture cannot place this step"
        previous = self.admission.server.handle_request

        def reject_request(request: wire.Request,
                           connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                           ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                return [wire.Refused(reason)]
            return previous(request, connection)

        with mock.patch.object(self.admission.server, "handle_request", side_effect=reject_request):
            result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertEqual([line for line in output.splitlines() if reason in line],
                         [f"verify.sh: target hana-gpu refused: admission service unavailable: {reason}"], output)
        self.assertEqual(self.local_runs(), [])

    def test_pinned_test_keeps_its_live_record_until_mac_becomes_available(self) -> None:
        self.assert_pinned_wait_keeps_its_live_record("test")

    def test_pinned_check_keeps_its_live_record_until_mac_becomes_available(self) -> None:
        self.assert_pinned_wait_keeps_its_live_record("check")

    def assert_pinned_wait_keeps_its_live_record(self, kind: str) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        paths = claim_state.StatePaths(Path(self.environment["MAC_TEST_STATE_DIR"]), "mac", platform="macos")
        start = process_start.process_start(os.getpid())
        assert isinstance(start, process_start.Started)
        owner = "86c49103-6143-4766-a2d8-f8041f7a9174"
        paths.directory.mkdir(parents=True, exist_ok=True)
        mac_test.write_json(paths.run, {
            "claim_id": "fixture-busy-claim", "episode": "fixture-busy-episode", "attempt": "fixture-busy-attempt",
            "pid": os.getpid(), "proc_start": start.start, "submitting_session": owner, "holder_session": owner,
            "worktree": str(self.root), "what": "private fixture work", "since": "2026-11-01T00:00:01+00:00",
        })
        waiter = self.root / "capture-pinned-wait.py"
        self.write_executable(waiter, r'''
import json
import os
from pathlib import Path
import runpy

with open(Path.home() / ".claude/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.direct.step_row_test_support import read_step_row
snapshot = Path(os.environ["TEST_RUNNER_STATE"], "waiting-step.json")
if not snapshot.exists():
    records = list(Path(os.environ["VERIFY_STEPS_DIR"]).glob("*.json"))
    assert len(records) == 1
    row = read_step_row(records[0].stem)
    snapshot.write_text(json.dumps(row))
    Path(os.environ["TEST_BUSY_CLAIM"]).unlink()
runpy.run_path(str(Path(os.environ["TEST_SOURCE_REPO"]) / "scripts/direct/local_release_wait.py"), run_name="__main__")
''')
        result = self.verify(kind, "sample", "--target", "mac", extra={
            "TEST_BUSY_CLAIM": str(paths.run), "VERIFY_LOCAL_RELEASE_WAIT_SCRIPT": str(waiter)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        replies = [wire.parse_reply(json.dumps(reply))
                   for line in (self.runner_state / "queue-events.jsonl").read_text().splitlines()
                   for reply in cast(list[dict[str, object]], cast(dict[str, object], json.loads(line))["replies"])]
        waits = [reply.wait for reply in replies if isinstance(reply, wire.PlacementWait)
                 and isinstance(reply.wait, wire.PlacementResourceWait)]
        self.assertTrue(waits)
        self.assertTrue(all(wait.resource == "mac" and wait.reason == "busy" for wait in waits))
        self.assertIn("busy: private fixture work since ", result.stderr)
        row = cast(dict[str, object], json.loads((self.runner_state / "waiting-step.json").read_text()))
        self.assertEqual((row["pinned_target"], row["state"]), ("mac", "waiting_ssh"))
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), [])
        self.assertEqual([event["target"] for event in self.ssh_events()], ["mac"])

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
