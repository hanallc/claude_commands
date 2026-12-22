"""Check SSH routing with private verification processes."""
from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest import mock
import json
import os

from scripts.build_queue import admission_protocol as wire, admission_service as service
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture


class VerifySshRoutingTests(VerifySshRoutingFixture):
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
        # List 2602: a producer's Mac pin is a Mac-only run, so the step names no pinned target.
        self.assertEqual((event["target"], event["pinned"]), ("mac", ""))
        self.assertFalse(event["token_held"])
        self.assertEqual(event["memory_reservation"], "")
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), [])
        self.assertEqual(self.routing_record()["target"], "mac")
        self.assertFalse(self.attempts()[0]["pinned"])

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
