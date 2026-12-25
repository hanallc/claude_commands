"""Real verify.sh Mac release events with disposable tools."""
from __future__ import annotations

import unittest
import os
from pathlib import Path
from typing import final
from scripts.build_queue import execution_identity
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.build_queue.admission_test_support import caller_admission
import subprocess
import sys
from dataclasses import replace
from unittest import mock
from scripts.build_queue import admission_protocol as wire, placement
from scripts.build_queue.placement_test_support import local_candidate, placement_request
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment


@final
class VerifyMacReleaseEventsTests(VerifyMacOffloadFixture):
    def test_an_episode_with_a_file_watches_no_queue_file(self) -> None:
        """The shell compares the line of the episode file, so the check watches the holds and reads no queue state."""
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        admission = root / "admission"
        marker = admission / "episodes" / "step-1"
        marker.parent.mkdir(parents=True)
        state = admission / "state.json"
        _ = state.write_text('{"current_assignments":{"step-1":"key"},' +
                             '"assignments":{"key":{"permission":{"kind":"PermissionAvailable"}}}}')
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}):
            for line in ("", "waiting\n", "assigned local natedev\n"):
                with self.subTest(line=line):
                    if line:
                        _ = marker.write_text(line)
                    watch = local_release_wait.check_local_release("call", marker.name, wait_for_assignment=True)
                    assert watch is not None
                    self.assertFalse(any(str(admission) in row for row in watch), watch)

    def test_the_refresh_line_is_half_of_the_estimate_time(self) -> None:
        from scripts.direct import local_release_wait
        from scripts.lib import conf

        root = self.root / "wait-log"
        configuration = config_environment(self.root / "refresh-config")
        with mock.patch.dict(os.environ, self.environment | configuration | {"BUILDLOG_DIR": str(root)}):
            seconds = conf.read("build_admission").whole("estimate_refresh_seconds")
            for episode, expected in (("step-1", [f"refresh {seconds // 2}"]), ("step:1", []), ("", [])):
                with self.subTest(episode=episode):
                    watch = local_release_wait.check_local_release("call", episode, wait_for_assignment=True)
                    assert watch is not None
                    self.assertEqual([row for row in watch if row.startswith("refresh ")], expected)
            with mock.patch.object(conf, "read", side_effect=conf.Unusable("fixture")):
                self.assertEqual(local_release_wait.refresh_lines(), [])

    def test_unsupported_episode_names_keep_the_state_watch(self) -> None:
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}):
            for episode in ("../step", ".", "..", "step:1", "step 1", "é"):
                with self.subTest(episode=episode):
                    watch = local_release_wait.check_local_release("call", episode, wait_for_assignment=True)
                    assert watch is not None
                    self.assertIn(f"watch {root / 'admission/state.json'}", watch)
                    self.assertFalse(any("/admission/episodes" in line for line in watch))

    def test_evidence_watches_the_queue_with_or_without_an_episode(self) -> None:
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        admission = root / "admission"
        admission.mkdir(parents=True)
        queue = f"watch {admission / 'queue.json'}"
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}):
            for episode, evidence in (("", True), ("", False), ("step-1", True), ("step-1", False)):
                with self.subTest(episode=episode, evidence=evidence):
                    watch = local_release_wait.check_local_release(
                        "call", episode, provider_evidence_pending=evidence, wait_for_assignment=True)
                    assert watch is not None
                    self.assertNotIn(f"watch {admission / 'state.json'}", watch)
                    self.assertEqual(queue in watch, evidence)
            _ = (admission / "queue.json").write_text("{}")
            watch = local_release_wait.check_local_release(
                "call", "step-1", provider_evidence_pending=True, wait_for_assignment=True)
            replacement = admission / "queue.json.new"
            _ = replacement.write_text("{}")
            _ = replacement.replace(admission / "queue.json")
            self.assert_stamp_moved(watch)

    def assert_stamp_moved(self, watch: list[str] | None) -> None:
        """The shell compares this stat form; a change must move it, or the wait sleeps to its deadline."""
        assert watch is not None
        paths = [line.removeprefix("watch ") for line in watch if line.startswith("watch ")]
        stamps = [line for line in watch if line.startswith("stamp ")]
        current = subprocess.run(["stat", "-L", "-c", "stamp %n %.9Y %i", "--", *paths], capture_output=True,
                                 text=True, check=False, timeout=TEST_HANG_GUARD_SECS).stdout.splitlines()
        self.assertTrue(stamps)
        self.assertNotEqual(current, stamps)

    def episode_line(self, episode: str) -> str:
        """Read the line that the service of the private admission fixture keeps for an episode."""
        return (Path(self.environment["BUILDLOG_DIR"]) / "admission/episodes" / episode).read_text()

    def test_local_release_before_routing_watcher_starts_needs_no_retry_wait(self) -> None:
        from scripts.direct import local_release_wait

        cycle = self.routing_fixture()
        call_id = "already-released"
        with mock.patch.dict(os.environ, self.environment), self.hold_environment():
            self.release_local_hold()
            self.assertIsNone(local_release_wait.check_local_release(call_id), "an admitted call must not wait")
        self.assert_no_pending_calls(cycle)
        admission = caller_admission(self, self.root, self.environment)
        with self.subTest(assignment="local"):
            admission.allow_next_start()
            occupied = admission.occupy_host()
            admission.free(0)
            request = placement_request(admission)
            request = replace(request, constraints=replace(request.constraints,
                candidates=(local_candidate(admission),)))
            with admission.loop_turn():
                _ = admission.server.handle_request(request)
                destination = request.constraints.candidates[0].destination
                admission.server.publish_host_evidence(placement.FreshHostEvidence(
                    admission.server.host_evidence_key(request, destination), admission.clock.now(), "",
                    placement.AllowedHost()))
                _ = admission.server.run_pass()
                self.assertNotIn(request.episode, admission.server.current_assignments)

            def assign() -> None:
                with admission.loop_turn():
                    admission.free(60 * 1024 ** 3)
                    _ = admission.server.run_pass()

            self.assertRegex(self.episode_line(request.episode), r"\Awaiting\b", "no assignment yet: the call must wait")
            assign()
            self.assertRegex(self.episode_line(request.episode), r"\A(assigned|available) local ")
            with admission.loop_turn():
                self.assertIn(request.episode, admission.server.current_assignments)
                granted = admission.server.ledger[request.episode].reply
                self.assertIsInstance(granted, wire.Admitted)
                assert isinstance(granted, wire.Admitted)
                admission.release(granted)
                admission.release(occupied)

        with self.subTest(assignment="consumed-remote"):
            request = placement_request(admission)
            destination = request.constraints.candidates[0].destination
            key = admission.server.host_evidence_key(request, destination)
            with admission.loop_turn():
                admission.server.publish_host_evidence(placement.FreshHostEvidence(
                    key, admission.clock.now(), "", placement.AllowedHost()))
                assigned, = admission.server.handle_request(request)
                self.assertIsInstance(assigned, wire.Assignment)
                assert isinstance(assigned, wire.Assignment)
                original = assigned.assignment
                claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                    "waiter-claim", original.episode, original.attempt)
                holder = placement.ClaimHolderIdentity(original.owner.host, original.owner.pid, original.owner.start_time)
                admission.server.publish_host_evidence(placement.FreshHostEvidence(key, admission.clock.now(), "",
                    placement.AllowedHost(), (placement.AdoptedProviderClaim(claim, holder, original.session,
                                                                            destination.host, ""),)))
                reply, = admission.server.handle_request(wire.ConsumePermission("waiter-consume", original, claim, holder))
                self.assertIsInstance(reply, wire.FirstAuthorization)
            new_attempts: list[str] = []

            def replace_consumed() -> None:
                with admission.loop_turn():
                    admission.clock.advance(1)
                    admission.server.publish_host_evidence(placement.FreshHostEvidence(
                        key, admission.clock.now(), "", placement.AllowedHost()))
                    _ = admission.server.handle_request(wire.ExecutionReport("waiter-settle", original, claim,
                        execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("busy"), placement.DispatchPathSettled()))
                    admission.clock.advance(1)
                    admission.server.publish_host_evidence(placement.FreshHostEvidence(
                        key, admission.clock.now(), "", placement.AllowedHost()))
                    replacement, = admission.server.handle_request(request)
                    if not isinstance(replacement, wire.Assignment):
                        raise AssertionError(f"the replacement was not assigned: {replacement}")
                    new_attempts.append(replacement.assignment.attempt)

            with admission.loop_turn():
                _ = admission.server.run_pass()
            self.assertEqual(self.episode_line(request.episode), f"assigned {destination.provider} {destination.target}\n")
            replace_consumed()
            self.assertEqual(self.episode_line(request.episode), f"available {destination.provider} {destination.target}\n")
            with admission.loop_turn():
                current = admission.server.assignments[admission.server.current_assignments[request.episode]]
                self.assertEqual(new_attempts, [current.assignment.attempt])
                self.assertNotEqual(current.assignment.attempt, original.attempt)
                self.assertIsInstance(current.permission, placement.PermissionAvailable)
                self.assertEqual(admission.server.handle_request(wire.CancelPlacement(
                    "end-waiter-row", request.episode, request.owner, "the observation is complete")), [wire.Ok()])

    def test_routing_off_linux_prints_no_stamps_and_wakes_after_release(self) -> None:
        from scripts.direct import local_release_wait

        cycle = self.routing_fixture()
        call_id = "polling-routing"
        with mock.patch.dict(os.environ, self.environment), self.hold_environment(), \
             mock.patch.object(sys, "platform", "darwin"):
            watch = local_release_wait.check_local_release(call_id)
            assert watch is not None
            self.assertTrue(watch)
            self.assertEqual([line for line in watch if not line.startswith("watch ")], [])
            self.release_local_hold()
            self.assertIsNone(local_release_wait.check_local_release(call_id))
            self.assertFalse((Path(self.environment["BUILD_HOLD_DIR"]) / "hana").exists())
        self.assert_no_pending_calls(cycle)

    def test_free_mac_wins_when_local_hold_was_released_in_the_same_pass(self) -> None:
        cycle = self.routing_fixture()
        process = self.start_routing()
        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            self.release_local_hold()
            _ = (self.runner_state / "mac-free").write_text("free\n")
            for request in admission.server.placement_requests.values():
                if request.owner.pid != process.pid:
                    continue
                for candidate in request.constraints.candidates:
                    key = admission.server.host_evidence_key(request, candidate.destination)
                    admission.server.publish_host_evidence(admission.server.host_probe(key))
            _ = admission.server.run_pass()
            _ = (self.runner_state / "continue-sleep").write_text("continue\n")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(len(self.runner_events()), 2)

        self.assert_no_pending_calls(cycle)
        self.assertEqual(self.routing_record()["target"], "mac")
        self.assertEqual(self.last_call()["mac"], "passed_filter")


if __name__ == "__main__":
    _ = unittest.main()
