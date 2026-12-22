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


@final
class VerifyMacReleaseEventsTests(VerifyMacOffloadFixture):
    def test_waiting_episode_ignores_state_rewrites_and_wakes_on_assignment(self) -> None:
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        admission = root / "admission"
        marker = admission / "episodes" / "step-1"
        marker.parent.mkdir(parents=True)
        _ = marker.write_text("waiting\n")
        state = admission / "state.json"
        _ = state.write_text("{}")
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}):
            watch = local_release_wait.check_local_release("call", marker.name, wait_for_assignment=True)
            assert watch is not None
            self.assertIn(f"watch {marker}", watch)
            self.assertNotIn(f"watch {marker.parent}", watch)
            self.assertNotIn(f"watch {state}", watch)
            self.assertNotIn(f"watch {admission / 'queue.json'}", watch)
            _ = state.write_text('{"current_assignments":{"other":"key"}}')
            self.assertEqual(local_release_wait.check_local_release(
                "call", marker.name, wait_for_assignment=True), watch)
            replacement = marker.with_suffix(".new")
            _ = replacement.write_text("assigned local natedev\n")
            _ = replacement.replace(marker)
            self.assert_stamp_moved(watch)
            self.assertIsNotNone(local_release_wait.check_local_release(
                "call", marker.name, wait_for_assignment=True), "the marker cannot grant permission")
            _ = state.write_text('{"current_assignments":{"step-1":"key"},' +
                                 '"assignments":{"key":{"assignment":{"destination":{"provider":"local"}}}}}')
            self.assertIsNone(local_release_wait.check_local_release(
                "call", marker.name, wait_for_assignment=True))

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

    def test_missing_episode_reads_state_once_and_watches_for_creation(self) -> None:
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        admission = root / "admission"
        marker = admission / "episodes" / "step-1"
        marker.parent.mkdir(parents=True)
        state = admission / "state.json"
        _ = state.write_text("{}")
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}), \
             mock.patch.object(local_release_wait, "episode_is_assigned",
                               wraps=local_release_wait.episode_is_assigned) as fallback:
            watch = local_release_wait.check_local_release("call", marker.name, wait_for_assignment=True)
            fallback.assert_called_once_with(state, marker.name)
            assert watch is not None
            self.assertIn(f"watch {marker.parent}", watch)
            self.assertIn(f"watch {marker}", watch)
            self.assertNotIn(f"watch {state}", watch)
            _ = state.write_text('{"current_assignments":{"step-1":"key"},' +
                                 '"assignments":{"key":{"permission":{"kind":"PermissionAvailable"}}}}')
            self.assertIsNone(local_release_wait.check_local_release(
                "call", marker.name, wait_for_assignment=True))
            _ = marker.write_text("waiting\n")
            self.assert_stamp_moved(watch)
            self.assertIsNone(local_release_wait.check_local_release(
                "call", marker.name, wait_for_assignment=True), "the state takes precedence over a stale marker")

    def test_evidence_watches_the_queue_with_or_without_an_episode(self) -> None:
        from scripts.direct import local_release_wait

        root = self.root / "wait-log"
        admission = root / "admission"
        marker = admission / "episodes" / "step-1"
        marker.parent.mkdir(parents=True)
        _ = marker.write_text("waiting\n")
        queue = f"watch {admission / 'queue.json'}"
        with mock.patch.dict(os.environ, self.environment | {"BUILDLOG_DIR": str(root)}):
            for episode, evidence in (("", True), ("", False), ("step-1", True), ("step-1", False), ("step-2", True)):
                with self.subTest(episode=episode, evidence=evidence):
                    watch = local_release_wait.check_local_release(
                        "call", episode, provider_evidence_pending=evidence, wait_for_assignment=True)
                    assert watch is not None
                    if episode:
                        self.assertIn(f"watch {marker.parent / episode}", watch)
                        self.assertNotIn(f"watch {admission / 'state.json'}", watch)
                    self.assertEqual(queue in watch, evidence)

    def publish_episode(self, episode: str, record: str) -> None:
        """Simulate the queue writer in the private admission fixture."""
        marker = Path(self.environment["BUILDLOG_DIR"]) / "admission/episodes" / episode
        marker.parent.mkdir(parents=True, exist_ok=True)
        replacement = marker.with_suffix(".new")
        _ = replacement.write_text(record + "\n")
        _ = replacement.replace(marker)

    def test_local_release_before_routing_watcher_starts_needs_no_retry_wait(self) -> None:
        from scripts.direct import local_release_wait

        cycle = self.routing_fixture()
        call_id = "already-released"
        with mock.patch.dict(os.environ, self.environment), self.hold_environment():
            self.release_local_hold()
            self.assertIsNone(local_release_wait.check_local_release(call_id), "an admitted call must not wait")
        self.assert_no_pending_calls(cycle)
        admission = caller_admission(self, self.root, self.environment)
        for timing in ("before-arm", "after-wait"):
            with self.subTest(assignment=timing):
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

                with mock.patch.dict(os.environ, self.environment):
                    if timing == "before-arm":
                        assign()
                        self.assertIsNone(local_release_wait.check_local_release(
                            call_id, request.episode, wait_for_assignment=True),
                            "an existing assignment must wake before waiting")
                    else:
                        watch = local_release_wait.check_local_release(call_id, request.episode,
                                                                       wait_for_assignment=True)
                        self.assertIsNotNone(watch, "no assignment yet: the call must wait")
                        assign()
                        self.publish_episode(request.episode, "assigned local natedev")
                        self.assert_stamp_moved(watch)
                        self.assertIsNone(local_release_wait.check_local_release(
                            call_id, request.episode, wait_for_assignment=True))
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

            with mock.patch.dict(os.environ, self.environment):
                watch = local_release_wait.check_local_release(call_id, request.episode, wait_for_assignment=True)
                self.assertIsNotNone(watch, "a consumed remote assignment must not wake the waiter")
                replace_consumed()
                self.publish_episode(request.episode, "available mac mac")
                self.assert_stamp_moved(watch)
                self.assertIsNone(local_release_wait.check_local_release(
                    call_id, request.episode, wait_for_assignment=True))
            with admission.loop_turn():
                current = admission.server.assignments[admission.server.current_assignments[request.episode]]
                self.assertEqual(new_attempts, [current.assignment.attempt])
                self.assertNotEqual(current.assignment.attempt, original.attempt)
                self.assertIsInstance(current.permission, placement.PermissionAvailable)
                self.assertEqual(admission.server.handle_request(wire.CancelPlacement(
                    "end-waiter-row", request.episode, request.owner, "the observation is complete")), [wire.Ok()])

    def assert_stamp_moved(self, watch: list[str] | None) -> None:
        """The shell compares this stat form; a change must move it, or the wait sleeps to its deadline."""
        assert watch is not None
        paths = [line.removeprefix("watch ") for line in watch if line.startswith("watch ")]
        stamps = [line for line in watch if line.startswith("stamp ")]
        current = subprocess.run(["stat", "-L", "-c", "stamp %n %.9Y %i", "--", *paths], capture_output=True,
                                 text=True, check=False, timeout=TEST_HANG_GUARD_SECS).stdout.splitlines()
        self.assertTrue(stamps)
        self.assertNotEqual(current, stamps)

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
