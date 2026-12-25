"""Placement preserves attempt identity and grants one execution authorization."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo
from typing import Literal, TextIO, cast, override

from scripts.mac_test import command_capture
from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_state
from scripts.alerts import switch as alert_switch
from scripts.build_queue import execution_identity
from scripts.build_queue.placement import MAC_LINUX_NO_ANSWER
from scripts.aws_target import cloud_gate, cloud_gate_run, gate_dispatch, ledger as aws_ledger
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, UNPINNED, Pinned, gate_pin
from scripts.aws_target.ledger_test_support import account_fixture_path
from scripts.build_hold import build_hold
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_hold.shared_state_defaults import ssh_hold_target
from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service, placement
from scripts.build_queue import admission_client as client, mac_run, queue_snapshot
from scripts.build_queue import admission_wire as status_wire
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue import cloud_progress, memory_feed, progress_profile
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, BUILD_QUEUE_ADDRESS, FixedSystemReader, GIB, only_admitted,
)
from scripts.buildlog import store
from scripts.build_targets import build_targets, mac_linux, target_config
from scripts.build_targets.gate_targets import AWS_FIRST_REASON
from scripts.mac_test.claim_state import RepositoryScope, WholeMacScope
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.agents import worker_lifecycle
from scripts.lint import memory_test_support
from scripts.lint.memory_test_support import write_config_fixture as write_config_fixture
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_pressure_reading
from scripts.lint import memory_admit as gate
from scripts.production import gate as production_gate
from scripts.production import staff
from scripts.production.gate_routes import ALL_MODULES, GateJobResult, GuestGateBlocked, ModuleCoverage, RecordSelection, SuiteMode
from scripts.message.unit_labels import UnitLabels
from scripts.lib import atomic_file, conf, free_space, process_start, user_zone
from scripts.lib.run_number import RunNumber
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.build_queue.queue_fixture import write_memory_config, write_process
from scripts.build_queue.placement_test_support import adopt_assignment, ALLOWED_HOST, assignment_for, authorize_mac, aws_gate_request, confirm_scaler_absent, consume_guest_permission, consume_permission, coordinator_holder, dispatch_probe_pending, FIXTURE_GUEST_ROUTE, FIXTURE_MAC_SCOPE, guest_gate, HANA_REPOSITORY, local_candidate, local_cargo_request, mac_claim_request, mac_linux_and_natedev_request, mac_linux_candidate, mac_linux_fixture, mac_outage_report, ManualEvidenceWorker, placement_request, PlacementFixture, publish_candidate, read_aws_gate_evidence, register_scaler, scaler_gate_request, scaler_launch, scoped_cargo_request, SUBMITTING_SESSION, with_cargo_folder, with_route_fields, write_mac_block, write_guest_launch, write_guest_no_start_proof, write_guest_proof
from scripts.build_queue.test_snapshot_codec import OLDER_CLIENTS, pinned_snapshot_reader
from scripts.build_targets.target_config import ANY_ELIGIBLE_TARGET, PinnedTarget, mac_linux_end_proof_journal
from scripts.message.session_send_test_support import forbid_real_sender


def setUpModule() -> None:
    forbid_real_sender()


class HanaGpuPlacementTests(unittest.TestCase):
    def test_renamed_hana_checkout_uses_the_hana_gpu_lane(self) -> None:
        with PlacementFixture() as fixture:
            destination = placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu",
                RepositoryScope("checkout", HANA_REPOSITORY), 1)
            initial = placement_request(fixture)
            request = replace(initial, constraints=replace(initial.constraints,
                selection=placement.PinnedHost("hana-gpu"), hana_gpu_region=Pinned("us-east-1"),
                candidates=(placement.PlacementCandidate(destination),)))
            _ = publish_candidate(fixture, request)
            self.assertEqual(assignment_for(fixture, request).destination, destination)

    def test_a_refused_hana_aws_try_returns_to_natedev_before_a_later_step(self) -> None:
        # An upload to AWS can outlast the remote start hold. The step then returns with its old arrival time (List 6037).
        hold_seconds = 600
        with PlacementFixture() as fixture:
            fixture.configure(estimate_refresh_seconds=hold_seconds + 60, remote_start_hold_seconds=hold_seconds)
            fixture.free(0)
            local = local_candidate(fixture)
            box = placement.PlacementCandidate(placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu",
                RepositoryScope("hana", HANA_REPOSITORY), 1))
            step = placement_request(fixture, since=fixture.clock.now() - 60)
            step = replace(step, constraints=replace(step.constraints, candidates=(box, local)))
            _ = publish_candidate(fixture, step)
            remote = assignment_for(fixture, step)
            self.assertEqual(remote.destination, box.destination)
            claim = adopt_assignment(fixture, step, remote)
            authorized, = fixture.server.handle_request(consume_permission("hana-aws", remote, claim))
            self.assertIsInstance(authorized, wire.FirstAuthorization)

            later = placement_request(fixture)
            later = replace(later, constraints=replace(later.constraints, candidates=(local,)))
            _ = publish_candidate(fixture, later)
            self.assertIsInstance(fixture.server.handle_request(later)[0], wire.PlacementWait)
            fixture.clock.advance(hold_seconds + 1)
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [later.owner.pid])

            reported, = fixture.server.handle_request(wire.ExecutionReport("daily-limit", remote, claim,
                execution_identity.ExecutionEvidenceUnavailable("daily_limit", fixture.clock.now()),
                placement.AttemptDeclined("daily_limit"), placement.DispatchPathSettled()))
            self.assertIsInstance(reported, wire.DispatchStatus)
            # The next reading has no claim of the try, so the queue ends the try.
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, step, placement.TemporaryExclusion("daily_limit"))
            _ = fixture.run_pass()
            self.assertNotIn(step.episode, fixture.server.current_assignments)
            for request in (step, later):
                local_only = replace(request, constraints=replace(request.constraints, candidates=(local,)))
                _ = publish_candidate(fixture, local_only)
            waiting, = fixture.server.handle_request(step)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual(waiting.since, step.since)
            self.assertEqual(fixture.queue_pids(), [step.owner.pid, later.owner.pid])

            fixture.free(64 * GIB)
            fixture.allow_next_start()
            _ = fixture.run_pass()
            started, = fixture.server.handle_request(step)
            assert isinstance(started, wire.LocalPlacementGranted), started
            self.assertEqual((started.assignment.destination, started.assignment.since), (local.destination, step.since))

    def test_a_hana_step_asks_aws_again_when_the_limit_has_room(self) -> None:
        wait_seconds = 180
        limited, room = placement.TemporaryExclusion("daily_limit"), placement.AllowedHost()
        # An older service saved the refusal as final. Its rows ask again too.
        for target, reason, saved_as_final in (("hana-gpu", "daily_limit", False), ("cargo-aws", "daily_limit", False),
                                               ("hana-gpu", "monthly_limit", True)):
            with self.subTest(target=target, reason=reason), PlacementFixture() as fixture:
                _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.cargo-aws=on\nlanes.cargo-aws.hana=2\n")
                fixture.configure(remote_decline_wait_seconds=wait_seconds)
                fixture.free(0)
                box = placement.PlacementCandidate(placement.PlacementDestination("ssh", target, target,
                    RepositoryScope("hana", HANA_REPOSITORY), 1))
                local = local_candidate(fixture)
                answers = [limited, room]
                asked: list[placement.SpendingRun] = []

                def spending(_bindings: object, _now: int, _wake: object, _daily_limit: object,
                             run: placement.SpendingRun) -> Future[service.ScalerEligibility]:
                    asked.append(run)
                    answer: Future[service.ScalerEligibility] = Future()
                    answer.set_result(answers.pop(0))
                    return answer

                def publish(step: wire.PlacementRequest) -> None:
                    _ = publish_candidate(fixture, step)
                    _ = publish_candidate(fixture, replace(step, constraints=replace(step.constraints, candidates=(local,))))

                def refuse(step: wire.PlacementRequest) -> None:
                    publish(step)
                    remote = assignment_for(fixture, step)
                    self.assertEqual(remote.destination, box.destination)
                    claim = adopt_assignment(fixture, step, remote)
                    authorized, = fixture.server.handle_request(consume_permission(f"start-{step.episode}", remote, claim))
                    self.assertIsInstance(authorized, wire.FirstAuthorization)
                    _ = fixture.server.handle_request(wire.ExecutionReport(f"refused-{step.episode}", remote, claim,
                        execution_identity.ExecutionEvidenceUnavailable(reason, fixture.clock.now()),
                        placement.AttemptDeclined(reason), placement.DispatchPathSettled()))
                    fixture.clock.advance(1)
                    publish(step)
                    _ = fixture.run_pass()

                def wait(steps: list[wire.PlacementRequest]) -> None:
                    for step in steps:
                        publish(step)
                        waiting, = fixture.server.handle_request(step)
                        assert isinstance(waiting, wire.PlacementWait), waiting
                        self.assertEqual(waiting.since, step.since)
                    self.assertEqual(fixture.queue_pids(), [step.owner.pid for step in steps])
                    self.assertEqual(fixture.server.current_assignments, {})

                with mock.patch.object(fixture.server.scaler_reader, "spending", side_effect=spending):
                    steps: list[wire.PlacementRequest] = []
                    for _index in range(2):
                        step = placement_request(fixture)
                        steps.append(replace(step, constraints=replace(step.constraints, candidates=(box, local))))
                        refuse(steps[-1])
                    if saved_as_final:
                        for key, saved in fixture.server.assignments.items():
                            fixture.server.assignments[key] = replace(saved, retry=placement.DoNotRetry(reason))
                    # Before the decline wait ends, AWS gets no question.
                    wait(steps)
                    self.assertEqual(asked, [])
                    # The limit is still reached. The two rows share one check, and each keeps its place.
                    fixture.clock.advance(wait_seconds)
                    wait(steps)
                    self.assertEqual(asked, [placement.SpendingRun.HANA])
                    # A new cost day gives room.
                    fixture.clock.advance(wait_seconds)
                    publish(steps[0])
                    again = assignment_for(fixture, steps[0])
                    self.assertEqual((again.destination, again.since), (box.destination, steps[0].since))
                    self.assertEqual(asked, [placement.SpendingRun.HANA] * 2)

    def test_only_a_spending_limit_lets_a_hana_step_ask_aws_again(self) -> None:
        for target in ("hana-gpu", "cargo-aws"):
            destination = placement.PlacementDestination("ssh", target, target, RepositoryScope("hana", HANA_REPOSITORY), 1)
            for reason in ("daily_limit", "monthly_limit"):
                with self.subTest(target=target, reason=reason):
                    self.assertEqual(placement.retry_decision(destination, reason, 10, 180), placement.RetryAt(190))
                    self.assertEqual(placement.retry_decision(destination, reason, 10, 180, pinned_host=True),
                                     placement.DoNotRetry(reason))
                    self.assertEqual(placement.retry_decision(destination, reason, 10, 180, "run_ends"),
                                     placement.DoNotRetry(reason))
            for reason in ("The Hana command is not supported", "The settings changed", "no tests to run"):
                with self.subTest(target=target, reason=reason):
                    self.assertEqual(placement.retry_decision(destination, reason, 10, 180), placement.DoNotRetry(reason))

    def test_hana_gpu_waits_for_both_assignment_limits(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\nlanes.hana-gpu.hana=2\n"
                + "pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n"
                + "settings.hana-gpu=cloud_gate.conf\n" + UNREACHABLE_WAIT_FIXTURE)
            _ = (fixture.root / "cloud_gate.conf").write_text(
                "execution_transport=hana-gpu\nspot_candidate_regions=us-east-1 us-east-2 us-west-2\n"
                + "# range: 1..60\napi_timeout_s=30\n# whole: 1..\nhana_gpu_runs_per_region=1\n")
            destination = placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu",
                RepositoryScope("hana", HANA_REPOSITORY), 1)

            def submit(region: str) -> tuple[wire.PlacementRequest, wire.Reply]:
                fixture.allow_next_start()
                initial = placement_request(fixture)
                owner = wire.Owner(initial.owner.pid, initial.owner.start_time)
                local = fixture.request(owner=owner, episode=initial.episode, since=initial.since, run=initial.run)
                constraints = replace(initial.constraints, selection=placement.PinnedHost("hana-gpu"),
                                      candidates=(placement.PlacementCandidate(destination),))
                request_file = fixture.root / "request.json"
                with (mock.patch.object(client, "step_request", return_value=local),
                      mock.patch.object(client, "placement_constraint_builder", return_value=mock.Mock(return_value=constraints))):
                    status = client.main(["place-step", "--once", "--pid", str(owner.pid), "--episode", initial.episode,
                        "--since", str(initial.since), "--region", region,
                        "--assignment-file", str(fixture.root / "assignment.json"), "--request-file", str(request_file),
                        "--", *constraints.command])
                self.assertEqual(status, 0)
                request = wire.parse_request(request_file.read_bytes())
                assert isinstance(request, wire.PlacementRequest), request
                self.assertEqual(request.constraints.hana_gpu_region, Pinned(region))
                _ = publish_candidate(fixture, request)
                reply, = fixture.connect(request).replies()
                return request, reply

            def final_step(run: wire.RunIdentity, position: int) -> wire.PlacementRequest:
                initial = placement_request(fixture)
                verify = records.VerifyCall("final", "verify final --target hana-gpu", position, 2)
                command = ("cargo", "check", "--workspace") if position == 1 else initial.constraints.command
                return replace(initial, run=run, identity=replace(initial.identity, verify=verify),
                    constraints=replace(initial.constraints, selection=placement.PinnedHost("hana-gpu"),
                        candidates=(placement.PlacementCandidate(destination),), command=command,
                        hana_gpu_region=Pinned("us-east-1")))

            for state, held_position, waiting_position in (
                ("concurrent step", 1, 1),
                ("later step", 2, 1),
                ("adopted claim", 1, 2),
                ("cleanup pending", 1, 2),
                ("cached reading without a claim", 1, 2),
                ("run ended", 1, 2),
            ):
                run = fixture.run_owner()
                fixture.clock.advance(1)
                fixture.allow_next_start()
                held_step = final_step(run, held_position)
                _ = publish_candidate(fixture, held_step)
                held_assignment = assignment_for(fixture, held_step)
                reference = placement.assigned_claim_reference(held_assignment)
                pending = placement.RetainedCleanupClaim(reference, "Cleanup is pending")
                adopted = placement.AdoptedProviderClaim(reference, coordinator_holder(held_assignment),
                    held_assignment.session, destination.host, "fixture")
                claims = (adopted,) if state == "adopted claim" else ()
                cleanup_claims = (pending,) if state == "cleanup pending" else ()
                if state == "run ended":
                    fixture.end_run(run)
                cached_without_claim = state == "cached reading without a claim"
                fixture.clock.advance(1)
                cached_at = fixture.clock.now()
                fixture.clock.advance(1)
                fixture.allow_next_start()
                next_step = final_step(run, waiting_position)
                if cached_without_claim:
                    next_step = replace(next_step, since=held_step.since)
                with self.subTest(state=state):
                    key = fixture.server.host_evidence_key(next_step, destination)
                    regions = ((reference.claim_id, Pinned("us-east-1")),) if claims or cleanup_claims else ()
                    evidence = placement.HanaGpuHostEvidence(key, cached_at, "fixture", ALLOWED_HOST,
                        claims=claims, cleanup_claims=cleanup_claims, claim_regions=regions)
                    fixture.provider_evidence[key] = evidence
                    fixture.server.publish_host_evidence(evidence)
                    reply, = fixture.connect(next_step).replies()
                    if not cached_without_claim:
                        fixture.clock.advance(1)
                        evidence = replace(evidence, observed_at=fixture.clock.now())
                        fixture.provider_evidence[key] = evidence
                        fixture.server.publish_host_evidence(evidence)
                        reply, = fixture.connect(next_step).replies()
                    assert isinstance(reply, wire.PlacementWait), reply
                    self.assertEqual(reply.eligibility[0].eligibility,
                                     placement.TemporaryExclusion("Hana GPU region us-east-1 is busy"))
                    if cleanup_claims or cached_without_claim:
                        fixture.clock.advance(1)
                        _ = publish_candidate(fixture, next_step)
                        fixture.clock.advance(1)
                        reply, = fixture.connect(next_step).replies()
                        self.assertIsInstance(reply, wire.Assignment)
                fixture.end_owner(wire.Owner(next_step.owner.pid, next_step.owner.start_time))
                fixture.end_owner(wire.Owner(held_step.owner.pid, held_step.owner.start_time))

            first, reply = submit("us-east-1")
            self.assertIsInstance(reply, wire.Assignment)
            same_region, reply = submit("us-east-1")
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertIsInstance(reply.eligibility[0].eligibility, placement.TemporaryExclusion)
            _, reply = submit("us-east-2")
            self.assertIsInstance(reply, wire.Assignment)
            over_total, reply = submit("us-west-2")
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(reply.eligibility[0].eligibility,
                             placement.TemporaryExclusion("All Hana GPU claims are in use"))
            assert isinstance(reply.wait, wire.PlacementResourceWait), reply
            self.assertEqual((reply.wait.resource, reply.wait.reason), ("hana-gpu", "All Hana GPU claims are in use"))
            with redirect_stderr(io.StringIO()) as output:
                client.WaitOutput().resource_wait(reply.wait)
            self.assertEqual(output.getvalue().strip(), "waiting for hana-gpu: All Hana GPU claims are in use")
            inputs = fixture.server.last_inputs
            assert isinstance(inputs, records.QueueInputs)
            self.assertNotIn(records.run_owner(over_total.owner.pid, over_total.owner.start_time), inputs.ordered_owners())
            self.assertNotIn(over_total.episode, fixture.server.reservations)

            fixture.end_owner(wire.Owner(first.owner.pid, first.owner.start_time))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, same_region)
            fixture.allow_next_start()
            _ = fixture.run_pass()
            resumed, = fixture.connect(same_region).replies()
            self.assertIsInstance(resumed, wire.Assignment)
            waiting, = fixture.connect(over_total).replies()
            self.assertIsInstance(waiting, wire.PlacementWait)

    def test_unpinned_hana_gpu_runs_only_use_total_queue_slots(self) -> None:
        evidence = placement.EvidenceNeeded("The fixture has no provider claims")
        region = Pinned("us-east-1")
        with PlacementFixture() as fixture:
            _ = (fixture.root / "cloud_gate.conf").write_text(
                "spot_candidate_regions=us-east-1\n# whole: 1..\nhana_gpu_runs_per_region=1\n")
            self.assertEqual(service.hana_gpu_capacity(UNPINNED, {"pinned": region}, 2, evidence),
                             placement.AllowedHost())
            self.assertEqual(service.hana_gpu_capacity(region, {"automatic": UNPINNED}, 2, evidence),
                             placement.AllowedHost())
            self.assertEqual(service.hana_gpu_capacity(UNPINNED, {"automatic": UNPINNED}, 1, evidence),
                             placement.TemporaryExclusion(placement.HANA_GPU_RUN_LIMIT_WAIT))

    def test_a_retained_hana_gpu_claim_leaves_other_runs_eligible(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            scope = RepositoryScope("hana", HANA_REPOSITORY)
            destination = placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu", scope, 1)
            reference = placement.ProviderClaimReference("ssh", "hana-gpu", scope, "older-claim", "older-run", "attempt")
            key = placement.HostEvidenceKey(destination, request.constraints.session, request.constraints.command, "fixture")
            allowed = placement.AllowedHost()
            evidence = placement.FreshHostEvidence(key, fixture.clock.now(), "fixture", allowed,
                cleanup_claims=(placement.RetainedCleanupClaim(reference, "Cleanup is pending"),))
            self.assertEqual(fixture.server.retained_claim_eligibility(request.episode, destination, evidence, allowed),
                             allowed)
            self.assertFalse(service.same_remote_resource(destination, destination))


class CargoFolderTests(unittest.TestCase):
    def test_the_same_local_folder_waits_without_memory_and_keeps_its_place(self) -> None:
        for prior_need in (0, 4 * GIB):
            with self.subTest(prior_need=prior_need), PlacementFixture() as fixture:
                first = local_cargo_request(fixture)
                folder = str(fixture.root / "target")
                granted, = fixture.connect(with_cargo_folder(first, folder)).replies()
                assert isinstance(granted, wire.LocalPlacementGranted)
                fixture.allow_next_start()
                second = local_cargo_request(fixture)
                if prior_need:
                    run = fixture.run_owner()
                    _ = fixture.finish_step(fixture.request(need=prior_need, run=run))
                    fixture.allow_next_start()
                    second = replace(second, run=run)
                second_line = with_cargo_folder(second, folder)
                waiting, = fixture.connect(second_line).replies()
                self.assertIsInstance(waiting, wire.PlacementWait)
                assert isinstance(waiting, wire.PlacementWait)
                assert isinstance(waiting.wait, wire.Wait)
                self.assertEqual(waiting.wait.text, "waits for the build in the same Cargo folder: fixture nextest")
                self.assertEqual(waiting.position, 1)
                if prior_need:
                    assert isinstance(second.run, wire.RunIdentity)
                    view, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(view, wire.ViewReply)
                    owner = records.run_owner(second.run.pid, second.run.start_time)
                    inputs = view.reading.explanation.decided_from
                    self.assertEqual(sum(memory.held for memory in gate.run_memories(inputs)
                                         if memory.owner == owner), 0)
                self.assertEqual(set(fixture.caller_reservations()), {first.episode})
                fixture.clock.advance(1)
                third = local_cargo_request(fixture)
                third_line = with_cargo_folder(third, str(fixture.root / "other-target"))
                behind, = fixture.connect(third_line).replies()
                assert isinstance(behind, wire.PlacementWait)
                self.assertEqual(behind.position, 2)
                self.assertEqual(fixture.queue_pids(), [second.owner.pid, third.owner.pid])
                self.assertEqual(set(fixture.caller_reservations()), {first.episode})

                fixture.release(granted.grant)
                _ = fixture.run_pass()
                resumed, = fixture.connect(second_line).replies()
                self.assertIsInstance(resumed, wire.LocalPlacementGranted)
                self.assertEqual(set(fixture.caller_reservations()), {second.episode})

    def test_cargo_folder_stays_claimed_until_the_orphaned_scope_empties(self) -> None:
        with PlacementFixture() as fixture:
            folder = placement.CargoFolder(fixture.root / "target")
            holder = scoped_cargo_request(fixture, folder)
            grant, = fixture.connect(holder).replies()
            assert isinstance(grant, wire.LocalPlacementGranted)
            key = execution_identity.attempt_key(holder.episode, grant.assignment.attempt)
            fixture.end_owner(wire.Owner(holder.owner.pid, holder.owner.start_time))
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[key].state, placement.ClosedAssignment)
            self.assertNotIn(holder.episode, fixture.server.current_assignments)
            self.assertIn(holder.episode, fixture.server.reservations)
            snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
            assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
            self.assertEqual(snapshot.inputs.occupied_cargo_folders, frozenset({folder}))

            config = fixture.server.last_usable_configuration
            assert isinstance(config, records.MemoryConfig)
            fixture.clock.advance(config.ended_placement_seconds + 1)
            _ = fixture.run_pass()
            self.assertNotIn(holder.episode, fixture.server.placement_requests)
            self.assertNotIn(key, fixture.server.assignments)
            fixture.restart()
            self.assertIn(holder.episode, fixture.server.reservations)

            run = fixture.run_owner()
            _ = fixture.finish_step(fixture.request(need=4 * GIB, run=run))
            fixture.allow_next_start()
            successor = replace(local_cargo_request(fixture), run=run)
            successor = replace(successor, constraints=replace(successor.constraints, cargo_folder=folder))
            waiting, = fixture.connect(successor).replies()
            assert isinstance(waiting, wire.PlacementWait)
            assert isinstance(waiting.wait, wire.Wait)
            assert isinstance(waiting.wait.reason, records.HeadAdmissionStatus)
            self.assertIsInstance(waiting.wait.reason.cause, placement.CargoFolderWait)
            self.assertEqual(waiting.position, 1)
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            run_key = records.run_owner(run.pid, run.start_time)
            self.assertEqual(sum(memory.held for memory in gate.run_memories(view.reading.explanation.decided_from)
                                 if memory.owner == run_key), 0)

            assert isinstance(holder.local, wire.LocalAdmissionContext)
            scope = Path(Path(holder.local.sidecar).read_text())
            _ = (scope / "cgroup.procs").write_text("")
            _ = (scope / "cgroup.events").write_text("populated 0\n")
            _ = fixture.run_pass()
            self.assertEqual(set(fixture.caller_reservations()), {successor.episode})
            resumed, = fixture.connect(successor).replies()
            self.assertIsInstance(resumed, wire.LocalPlacementGranted)

    def test_restart_recovers_a_legacy_cargo_folder_once(self) -> None:
        for evidence in ("current", "closed", "pruned"):
            with self.subTest(evidence=evidence), PlacementFixture() as fixture:
                folder = placement.CargoFolder(fixture.root / "target")
                holder = scoped_cargo_request(fixture, folder)
                grant, = fixture.connect(holder).replies()
                assert isinstance(grant, wire.LocalPlacementGranted)
                if evidence != "current":
                    fixture.end_owner(wire.Owner(holder.owner.pid, holder.owner.start_time))
                    _ = fixture.run_pass()
                    self.assertNotIn(holder.episode, fixture.server.current_assignments)
                if evidence == "pruned":
                    config = fixture.server.last_usable_configuration
                    assert isinstance(config, records.MemoryConfig)
                    fixture.clock.advance(config.ended_placement_seconds + 1)
                    _ = fixture.run_pass()
                    self.assertNotIn(holder.episode, fixture.server.placement_requests)

                path = fixture.state_dir / "state.json"
                raw_state = cast(dict[str, object], json.loads(path.read_text()))
                raw_reservations = cast(dict[str, dict[str, object]], raw_state["reservations"])
                del raw_reservations[holder.episode]["cargo_folder"]
                _ = path.write_text(json.dumps(raw_state))
                with redirect_stderr(io.StringIO()) as warnings:
                    fixture.restart()
                expected = placement.NoCargoFolder() if evidence == "pruned" else folder
                self.assertEqual(fixture.server.reservations[holder.episode].cargo_folder, expected)
                self.assertEqual(admission_state.read_state(fixture.state_dir).reservations[holder.episode].cargo_folder, expected)
                saved = cast(dict[str, object], json.loads(path.read_text()))
                self.assertEqual(cast(dict[str, dict[str, object]], saved["reservations"])[holder.episode]["cargo_folder"],
                                 codec.snapshot_value(expected))
                message = f"cannot recover the Cargo folder for reservation {grant.grant.reservation}"
                self.assertEqual(warnings.getvalue().count(message), int(evidence == "pruned"))
                with redirect_stderr(io.StringIO()) as warnings:
                    fixture.restart()
                self.assertNotIn(message, warnings.getvalue())

    def test_distinct_local_folders_can_run_together(self) -> None:
        with PlacementFixture() as fixture:
            requests = (local_cargo_request(fixture), local_cargo_request(fixture))
            for number, request in enumerate(requests):
                path = str(fixture.root / f"target-{number}")
                granted, = fixture.connect(with_cargo_folder(request, path)).replies()
                self.assertIsInstance(granted, wire.LocalPlacementGranted)
                saved = fixture.server.placement_requests[request.episode]
                self.assertEqual(cast(dict[str, object], codec.snapshot_value(saved.constraints)).get("cargo_folder"),
                                 {"kind": "CargoFolder", "path": path})
                fixture.allow_next_start()
            self.assertEqual(set(fixture.caller_reservations()), {request.episode for request in requests})

    def test_the_snapshot_records_two_occupied_cargo_folders(self) -> None:
        with PlacementFixture() as fixture:
            folders = [fixture.root / "target-b", fixture.root / "target-a"]
            for folder in folders:
                request = local_cargo_request(fixture)
                reply, = fixture.connect(with_cargo_folder(request, str(folder))).replies()
                self.assertIsInstance(reply, wire.LocalPlacementGranted)
                fixture.allow_next_start()
            waiting = local_cargo_request(fixture)
            reply, = fixture.server.handle_request(replace(waiting, constraints=replace(
                waiting.constraints, cargo_folder=placement.CargoFolder(folders[0]))))
            self.assertIsInstance(reply, wire.PlacementWait)
            snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
            assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
            self.assertEqual(snapshot.inputs.occupied_cargo_folders,
                             frozenset(placement.CargoFolder(folder) for folder in folders))

    def test_an_older_waiter_keeps_the_freed_folder_before_a_continuation(self) -> None:
        with PlacementFixture() as fixture:
            folder = str(fixture.root / "target")
            holder = local_cargo_request(fixture)
            active, = fixture.connect(with_cargo_folder(holder, folder)).replies()
            assert isinstance(active, wire.LocalPlacementGranted)
            fixture.allow_next_start()
            run = fixture.run_owner()
            prior = fixture.request(run=run)
            prior_grant = only_admitted(fixture.server.handle_request(prior))
            fixture.allow_next_start()
            older = replace(local_cargo_request(fixture), since=prior.since - 1)
            reply, = fixture.connect(with_cargo_folder(older, folder)).replies()
            self.assertIsInstance(reply, wire.PlacementWait)
            later = replace(local_cargo_request(fixture), run=run)
            reply, = fixture.connect(with_cargo_folder(later, folder)).replies()
            self.assertIsInstance(reply, wire.PlacementWait)
            self.assertEqual(fixture.queue_pids(), [older.owner.pid, later.owner.pid])

            fixture.release(active.grant)
            fixture.release(prior_grant)
            _ = fixture.run_pass()

            self.assertEqual(set(fixture.caller_reservations()), {older.episode})
            self.assertEqual(set(fixture.server.waiters), {later.episode})

    def test_a_remote_grant_preserves_the_later_local_continuation(self) -> None:
        with PlacementFixture() as fixture:
            folder = str(fixture.root / "target")
            run = fixture.run_owner()
            prior = fixture.request(run=run)
            prior_grant = only_admitted(fixture.server.handle_request(prior))
            remote = placement_request(fixture, since=prior.since - 1)
            _ = publish_candidate(fixture, remote, placement.TemporaryExclusion("busy"))
            older = replace(remote, constraints=replace(remote.constraints,
                candidates=(*remote.constraints.candidates, local_candidate(fixture))))
            older_line = with_cargo_folder(older, folder)
            reply, = fixture.connect(older_line).replies()
            self.assertIsInstance(reply, wire.PlacementWait)
            later = replace(local_cargo_request(fixture), run=run)
            later_line = with_cargo_folder(later, folder)
            reply, = fixture.connect(later_line).replies()
            self.assertIsInstance(reply, wire.PlacementWait)

            fixture.release(prior_grant)
            _ = publish_candidate(fixture, remote)
            _ = fixture.run_pass()

            assigned, = fixture.connect(older_line).replies()
            assert isinstance(assigned, wire.Assignment)
            self.assertEqual(assigned.assignment.destination, remote.constraints.candidates[0].destination)
            self.assertEqual(set(fixture.caller_reservations()), set())

            claim = adopt_assignment(fixture, older, assigned.assignment)
            authorized, = fixture.connect(consume_permission("remote-authorized", assigned.assignment, claim)).replies()
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            execution = execution_identity.ProcessExecution(assigned.assignment.destination.host, "host-generation-a", 700001, "start")
            _ = fixture.connect(wire.ExecutionReport("remote-started", assigned.assignment, claim,
                execution_identity.ObservedExecution(execution), placement.AttemptRunning())).replies()
            fixture.allow_next_start()
            _ = fixture.run_pass()
            self.assertEqual(set(fixture.caller_reservations()), {later.episode})

    def test_a_symlink_and_its_target_share_the_local_folder(self) -> None:
        with PlacementFixture() as fixture:
            target = fixture.root / "target"
            target.mkdir()
            alias = fixture.root / "alias"
            alias.symlink_to(target, target_is_directory=True)
            first = local_cargo_request(fixture)
            active, = fixture.connect(with_cargo_folder(first, str(alias))).replies()
            self.assertIsInstance(active, wire.LocalPlacementGranted)
            fixture.allow_next_start()
            second = local_cargo_request(fixture)
            reply, = fixture.connect(with_cargo_folder(second, str(target))).replies()
            self.assertIsInstance(reply, wire.PlacementWait)
            self.assertEqual(set(fixture.caller_reservations()), {first.episode})

    def test_wait_output_names_the_cargo_folder_block_at_the_head(self) -> None:
        with PlacementFixture() as fixture:
            folder = str(fixture.root / "target")
            first = local_cargo_request(fixture)
            active, = fixture.connect(with_cargo_folder(first, folder)).replies()
            self.assertIsInstance(active, wire.LocalPlacementGranted)
            fixture.allow_next_start()
            second = local_cargo_request(fixture)
            reply, = fixture.connect(with_cargo_folder(second, folder)).replies()
            assert isinstance(reply, wire.PlacementWait)
            assert isinstance(reply.wait, wire.Wait)
            with redirect_stderr(io.StringIO()) as output:
                client.WaitOutput()(reply.wait)
            self.assertIn("head: waits for the build in the same Cargo folder", output.getvalue())

    def test_view_keeps_the_cargo_folder_wait_until_the_next_pass(self) -> None:
        with PlacementFixture() as fixture:
            folder = str(fixture.root / "target")
            first = local_cargo_request(fixture)
            active, = fixture.connect(with_cargo_folder(first, folder)).replies()
            assert isinstance(active, wire.LocalPlacementGranted)
            fixture.allow_next_start()
            second = local_cargo_request(fixture)
            reply, = fixture.connect(with_cargo_folder(second, folder)).replies()
            self.assertIsInstance(reply, wire.PlacementWait)

            with mock.patch.object(fixture.server, "run_pass", side_effect=AssertionError("unexpected full pass")):
                fixture.release(active.grant)
                viewed, = fixture.server.handle_request(wire.ViewRequest())

            assert isinstance(viewed, wire.ViewReply)
            head = viewed.reading.explanation.head
            assert isinstance(head, records.HeadExplanation)
            self.assertEqual(head.waiter.pid, second.owner.pid)
            self.assertIsInstance(head.cause, placement.CargoFolderWait)
            _ = fixture.run_pass()
            self.assertEqual(set(fixture.caller_reservations()), {second.episode})

    def test_mixed_request_uses_a_free_remote_slot_when_the_local_folder_is_busy(self) -> None:
        for another_remote_step in (False, True):
            with self.subTest(another_remote_step=another_remote_step), PlacementFixture() as fixture:
                local = local_cargo_request(fixture)
                folder = str(fixture.root / "target")
                granted, = fixture.connect(with_cargo_folder(local, folder)).replies()
                assert isinstance(granted, wire.LocalPlacementGranted)
                fixture.allow_next_start()

                older = local_cargo_request(fixture)
                waiting, = fixture.connect(with_cargo_folder(older, folder)).replies()
                assert isinstance(waiting, wire.PlacementWait)
                assert isinstance(waiting.wait, wire.Wait)
                assert isinstance(waiting.wait.reason, records.HeadAdmissionStatus)
                self.assertIsInstance(waiting.wait.reason.cause, placement.CargoFolderWait)
                self.assertEqual(waiting.position, 1)
                self.assertEqual(waiting.wait.text, "waits for the build in the same Cargo folder: fixture nextest")
                fixture.clock.advance(1)

                remote = placement_request(fixture)
                if another_remote_step:
                    other = placement_request(fixture)
                    destination = replace(other.constraints.candidates[0].destination, scope=RepositoryScope("other"))
                    other = replace(other, constraints=replace(other.constraints,
                        candidates=(placement.PlacementCandidate(destination),)))
                    _ = publish_candidate(fixture, other)
                    other_reply, = fixture.connect(with_cargo_folder(other, folder)).replies()
                    assert isinstance(other_reply, wire.Assignment)

                _ = publish_candidate(fixture, remote)
                mixed = replace(remote, constraints=replace(remote.constraints,
                    candidates=(local_candidate(fixture), *remote.constraints.candidates)))
                reply, = fixture.connect(with_cargo_folder(mixed, folder)).replies()
                self.assertIsInstance(reply, wire.Assignment)
                assert isinstance(reply, wire.Assignment)
                self.assertEqual(reply.assignment.destination, remote.constraints.candidates[0].destination)
                self.assertEqual(set(fixture.caller_reservations()), {local.episode})
                self.assertEqual(fixture.queue_pids(), [older.owner.pid, mixed.owner.pid])

    def test_relative_folder_is_refused_and_an_older_request_still_runs(self) -> None:
        with PlacementFixture() as fixture:
            request = local_cargo_request(fixture)
            malformed = with_cargo_folder(request, "target")
            with self.assertRaises(ValueError):
                _ = wire.parse_request(malformed)
            refused, = fixture.connect(malformed).replies()
            self.assertIsInstance(refused, wire.Refused)

            envelope = cast(dict[str, object], json.loads(wire.encode_request(request)))
            data = cast(dict[str, object], envelope["data"])
            constraints = cast(dict[str, object], data["constraints"])
            _ = constraints.pop("cargo_folder", None)
            legacy = json.dumps(envelope) + "\n"
            decoded = wire.parse_request(legacy)
            self.assertEqual(decoded, request)
            assert isinstance(decoded, wire.PlacementRequest)
            self.assertEqual(cast(dict[str, object], codec.snapshot_value(decoded.constraints)).get("cargo_folder"),
                             {"kind": "NoCargoFolder"})
            granted, = fixture.connect(legacy).replies()
            self.assertIsInstance(granted, wire.LocalPlacementGranted)

    def test_wire_and_snapshot_keep_both_folder_tags(self) -> None:
        with PlacementFixture() as fixture:
            request = local_cargo_request(fixture)
            folder = fixture.root / "target"
            for line, tagged in ((wire.encode_request(request), {"kind": "NoCargoFolder"}),
                                 (with_cargo_folder(request, str(folder)), {"kind": "CargoFolder", "path": str(folder)})):
                with self.subTest(tag=tagged["kind"]):
                    decoded = wire.parse_request(line)
                    assert isinstance(decoded, wire.PlacementRequest)
                    snapshot = cast(dict[str, object], codec.snapshot_value(decoded.constraints))
                    self.assertEqual(snapshot.get("cargo_folder"), tagged)
                    self.assertEqual(codec.parse_snapshot_value(snapshot, placement.PlacementConstraints), decoded.constraints)
                    self.assertEqual(wire.parse_request(wire.encode_request(decoded)), decoded)


class ManualSpendingReader(service.InProcessScalerReader):
    """Hold each AWS spending check until the test gives its answer."""

    def __init__(self) -> None:
        self.checks: list[tuple[tuple[gate_dispatch.GateDispatchBinding, ...], Future[service.ScalerEligibility]]] = []

    @override
    def spending(self, bindings: tuple[gate_dispatch.GateDispatchBinding, ...], now: int, wake: Callable[[], None],
                 daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 run: placement.SpendingRun = placement.SpendingRun.GATE) -> Future[service.ScalerEligibility]:
        _ = daily_limit, run
        check: Future[service.ScalerEligibility] = Future()
        check.add_done_callback(lambda _done: wake())
        self.checks.append((bindings, check))
        return check


class AwsGatePlacementTests(unittest.TestCase):
    def test_moves_report_the_order_after_merge_tests_keep_first_place(self) -> None:
        from scripts.build_queue.test_queue_order import move_line

        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            now = fixture.clock.now()
            for index, kind in enumerate((placement.STANDARD_RUN, placement.MERGE_TEST_RUN,
                                          placement.STANDARD_RUN, placement.MERGE_TEST_RUN)):
                request = fixture.request(since=now + index)
                request = replace(request, identity=replace(request.identity, run_kind=kind))
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
            line = move_line(fixture)
            merge_first, merge_second, standard_first, standard_second = [row.row_id for row in line.members]
            moved, = fixture.server.handle_request(wire.QueueMoveRequest(
                "standard-to-head", standard_second, line.revision, wire.QueueHeadDrop()))
            assert isinstance(moved, wire.QueueMoved)
            self.assertEqual([row.row_id for row in moved.line.members],
                             [merge_first, merge_second, standard_second, standard_first])
            self.assertEqual(moved.new_place, 3)
            self.assertEqual(move_line(fixture), moved.line)
            dropped, = fixture.server.handle_request(wire.QueueMoveRequest(
                "merge-to-tail", merge_first, moved.line.revision, wire.QueueDrop(standard_first, "after")))
            assert isinstance(dropped, wire.QueueMoved)
            self.assertEqual([row.row_id for row in dropped.line.members],
                             [merge_second, merge_first, standard_second, standard_first])
            self.assertEqual(dropped.new_place, 2)
            self.assertEqual(move_line(fixture), dropped.line)

    def test_cross_group_moves_keep_every_row(self) -> None:
        from scripts.build_queue.test_queue_order import move_line

        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            now = fixture.clock.now()
            for index, kind in enumerate((placement.MERGE_TEST_RUN, placement.MERGE_TEST_RUN,
                                          placement.STANDARD_RUN, placement.STANDARD_RUN)):
                request = fixture.request(since=now + index)
                request = replace(request, identity=replace(request.identity, run_kind=kind))
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
            line = move_line(fixture)
            merge_a, merge_b, standard_a, standard_b = [row.row_id for row in line.members]
            first, = fixture.server.handle_request(wire.QueueMoveRequest(
                "merge-after-standard", merge_a, line.revision, wire.QueueDrop(standard_b, "after")))
            assert isinstance(first, wire.QueueMoved)
            second, = fixture.server.handle_request(wire.QueueMoveRequest(
                "standard-after-merge", standard_b, first.line.revision, wire.QueueDrop(merge_a, "after")))
            assert isinstance(second, wire.QueueMoved)
            self.assertEqual([row.row_id for row in second.line.members], [merge_b, merge_a, standard_b, standard_a])
            self.assertEqual(move_line(fixture), second.line)
            self.assertEqual((first.new_place, second.new_place), (2, 3))
            self.assertIn("group", first.notice)
            self.assertIn("group", second.notice)
            self.assertEqual(wire.parse_reply(wire.encode_reply(second)), second)
            cycle = (admission_state.QueuePin(merge_a, admission_state.QueueRowAnchor(standard_b)),
                     admission_state.QueuePin(standard_b, admission_state.QueueRowAnchor(merge_a)))
            order = [merge_a, merge_b, standard_a, standard_b]
            self.assertCountEqual(service.pinned_order(order, cycle), order)

    def test_merge_kind_round_trips_and_old_requests_use_the_standard_kind(self) -> None:
        with PlacementFixture() as fixture:
            standard = scaler_gate_request(fixture)
            merge = replace(standard, identity=replace(standard.identity, run_kind=placement.MERGE_TEST_RUN))
            self.assertNotIn('"run_kind"', wire.encode_request(standard))
            self.assertEqual(wire.parse_request(wire.encode_request(standard)), standard)
            self.assertEqual(wire.parse_request(wire.encode_request(merge)), merge)

    def test_an_aws_grant_needs_a_spending_answer_for_the_current_grants(self) -> None:
        """The pass never waits for the check, and a new grant makes the earlier answer unusable."""
        with PlacementFixture() as fixture:
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                fixture.configure_cloud_lanes(2)
                reader = ManualSpendingReader()
                fixture.server.scaler_reader = reader
                first = aws_gate_request(fixture)
                _ = read_aws_gate_evidence(fixture, first)
                second = aws_gate_request(fixture)
                _ = read_aws_gate_evidence(fixture, second)
                for request in (first, second):
                    waiting, = fixture.server.handle_request(request)
                    self.assertIsInstance(waiting, wire.PlacementWait)
                (bindings, check), = reader.checks
                self.assertEqual(bindings, ())
                self.assertEqual(fixture.server.current_assignments, {})

                check.set_result(ALLOWED_HOST)
                _ = fixture.run_pass()
                self.assertIn(first.episode, fixture.server.current_assignments)
                self.assertNotIn(second.episode, fixture.server.current_assignments)
                granted = fixture.server.assignments[fixture.server.current_assignments[first.episode]].assignment
                (_, _), (bindings, check) = reader.checks
                self.assertEqual([binding.claim for binding in bindings], [placement.assigned_claim_reference(granted)])

                _ = fixture.run_pass()
                self.assertNotIn(second.episode, fixture.server.current_assignments)
                check.set_result(placement.TemporaryExclusion("AWS spending evidence is unavailable. ended"))
                _ = fixture.run_pass()
                self.assertNotIn(second.episode, fixture.server.current_assignments)
                self.assertEqual(len(reader.checks), 2)

                fixture.clock.advance(fixture.server._waiting_pass_interval())  # pyright: ignore[reportPrivateUsage]
                _ = fixture.run_pass()
                _, check = reader.checks[2]
                check.set_result(ALLOWED_HOST)
                _ = fixture.run_pass()
                self.assertIn(second.episode, fixture.server.current_assignments)

    def test_a_run_that_replaces_a_waiting_aws_run_starts_in_its_place(self) -> None:
        """The new run starts before a run that asked after the old run, and the old run leaves the line."""
        from scripts.build_queue.test_place_take import run_number, show_number

        with (PlacementFixture() as fixture, mock.patch.dict(
                os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            fixture.configure_cloud_lanes(1)

            def unit_gate(unit: str, *replaces: RunNumber) -> tuple[wire.PlacementRequest, wire.Reply]:
                fixture.clock.advance(10)
                request = aws_gate_request(fixture)
                run = fixture.run_owner()
                show_number(fixture, run, run_number(run))
                request = replace(request, run=run, identity=replace(
                    request.identity, unit=unit, job=StepJob("test-affected"), replaces=replaces))
                _ = read_aws_gate_evidence(fixture, request)
                reply, = fixture.server.handle_request(request)
                return request, reply

            running, _ = unit_gate("other")
            self.assertIn(running.episode, fixture.server.current_assignments)
            old, waits = unit_gate("queue")
            self.assertIsInstance(waits, wire.PlacementWait)
            between, waits = unit_gate("other")
            self.assertIsInstance(waits, wire.PlacementWait)
            assert isinstance(old.run, wire.RunIdentity)
            new, waits = unit_gate("queue", run_number(old.run))
            self.assertIsInstance(waits, wire.PlacementWait)
            self.assertNotIn(old.episode, fixture.server.placement_requests)

            fixture.configure_cloud_lanes(2)
            for request in (between, new):
                _ = read_aws_gate_evidence(fixture, request)
            _ = fixture.run_pass()
            self.assertIn(new.episode, fixture.server.current_assignments)
            self.assertNotIn(between.episode, fixture.server.current_assignments)

    def test_a_run_outside_the_daily_limit_starts_when_the_day_is_full(self) -> None:
        """A full day holds a counted AWS run; nate's words give a run its own spending answer, and it starts."""
        with PlacementFixture() as fixture:
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                fixture.configure_cloud_lanes(2)
                counted = aws_gate_request(fixture, daily_room=False)
                second = aws_gate_request(fixture)
                outside = replace(second, constraints=replace(second.constraints, command=(
                    *second.constraints.command, OUTSIDE_DAILY_LIMIT_FLAG, "run the ten box trials")))
                for request in (counted, outside):
                    _ = read_aws_gate_evidence(fixture, request)
                    _ = fixture.server.handle_request(request)
                _ = fixture.run_pass()
                self.assertIn(outside.episode, fixture.server.current_assignments)
                self.assertNotIn(counted.episode, fixture.server.current_assignments)
                held, = fixture.server.placement_eligibility[counted.episode]
                assert isinstance(held.eligibility, placement.TemporaryExclusion), held
                self.assertIn("daily_limit", held.eligibility.reason)

    def test_gate_without_target_metadata_gets_the_aws_first_hold(self) -> None:
        for pending in ("reading", "spending"):
            with (self.subTest(pending=pending), PlacementFixture() as fixture, mock.patch.dict(
                    os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                fixture.configure_cloud_lanes(2)
                fixture.server.scaler_reader = ManualSpendingReader()
                request = aws_gate_request(fixture)
                local = local_candidate(fixture)
                request = replace(request, route=ANY_ELIGIBLE_TARGET, constraints=replace(
                    request.constraints, candidates=(*request.constraints.candidates, local)))
                if pending == "spending":
                    _ = read_aws_gate_evidence(fixture, request)
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.PlacementWait), reply
                self.assertIn(placement.CandidateEligibility(local.destination,
                    placement.TemporaryExclusion(AWS_FIRST_REASON)), reply.eligibility)

    def test_aws_first_holds_the_gate_until_aws_is_off(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request = aws_gate_request(fixture)
            local = local_candidate(fixture)
            request = replace(request, route=PinnedTarget(local.destination.target),
                profile=replace(request.profile, repo="claude_commands"),
                identity=replace(request.identity, gate_targets=None),
                constraints=replace(request.constraints, candidates=(local,)))
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(reply.eligibility, (placement.CandidateEligibility(local.destination,
                placement.TemporaryExclusion(AWS_FIRST_REASON)),))
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.LocalPlacementGranted), reply
            self.assertEqual(reply.assignment.destination, local.destination)

    def test_an_aws_grant_records_aws_first_when_natedev_is_low_on_memory(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            _ = only_admitted(fixture.server.handle_request(fixture.request(need=GIB)))
            fixture.allow_next_start()
            fixture.free(2 * GIB)
            request = aws_gate_request(fixture)
            local = local_candidate(fixture)
            targets = placement.GateTargets(("claude-aws", "natedev"), ())
            request = replace(request, route=ANY_ELIGIBLE_TARGET,
                identity=replace(request.identity, gate_targets=targets),
                constraints=replace(request.constraints, candidates=(*request.constraints.candidates, local)))
            _ = read_aws_gate_evidence(fixture, request)
            assignment = assignment_for(fixture, request)
            self.assertEqual(assignment.destination.target, "claude-aws")
            fixture.restart()
            saved = fixture.server.assignments[fixture.server.current_assignments[request.episode]]
            reasons = memory_feed.gate_target_reasons(targets, saved.placement_candidates, targets.names,
                                                      running=assignment.destination.target)
            self.assertIn(f"natedev: {AWS_FIRST_REASON}", reasons)

    def test_an_aws_grant_records_aws_first_when_the_guest_is_busy(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            _ = mac_linux_fixture(fixture)
            request = aws_gate_request(fixture)
            _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=claude-aws,mac-linux,natedev\n")
            guest = mac_linux_candidate()
            first = placement_request(fixture)
            first = replace(first, constraints=replace(first.constraints, candidates=(guest,)))
            targets = placement.GateTargets(("claude-aws", "mac-linux"), ())
            request = replace(request, route=ANY_ELIGIBLE_TARGET, since=first.since + 0.01,
                identity=replace(request.identity, gate_targets=targets),
                constraints=replace(request.constraints, candidates=(*request.constraints.candidates, guest)))
            for step in (first, request):
                waiting, = fixture.server.handle_request(step)
                self.assertIsInstance(waiting, wire.PlacementWait)
            _ = publish_candidate(fixture, first)
            _ = publish_candidate(fixture, replace(request, constraints=replace(request.constraints, candidates=(guest,))))
            _ = read_aws_gate_evidence(fixture, request)
            _ = fixture.run_pass()
            first_saved = fixture.server.assignments[fixture.server.current_assignments[first.episode]]
            saved = fixture.server.assignments[fixture.server.current_assignments[request.episode]]
            self.assertEqual(first_saved.assignment.destination, guest.destination)
            self.assertEqual(saved.assignment.destination.target, "claude-aws")
            reasons = memory_feed.gate_target_reasons(targets, saved.placement_candidates, targets.names,
                                                       running=saved.assignment.destination.target)
            self.assertIn(f"mac-linux: {AWS_FIRST_REASON}", reasons)

    def test_the_aws_daily_limit_keeps_a_default_gate_waiting(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request = aws_gate_request(fixture, daily_room=False)
            _ = read_aws_gate_evidence(fixture, request)
            targets = placement.GateTargets(("natedev", "claude-aws"), ())
            request = replace(request, route=ANY_ELIGIBLE_TARGET,
                identity=replace(request.identity, gate_targets=targets),
                constraints=replace(request.constraints, candidates=(local_candidate(fixture), *request.constraints.candidates)))
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.PlacementWait), reply
            reasons = memory_feed.gate_target_reasons(targets, reply.eligibility, targets.names)
            self.assertIn("aws: the daily spending limit has no room for this gate now", reasons)
            self.assertIn(f"natedev: {AWS_FIRST_REASON}", reasons)

    def test_a_cost_file_change_waits_for_a_new_check_and_never_excludes_aws(self) -> None:
        """A changed cost file gives no answer. The queue starts one new check each waiting pass."""
        changed = placement.EvidenceNeeded("Cost files changed during the spending check")
        for files in ("still", "always changing"):
            with self.subTest(files=files), PlacementFixture() as fixture, mock.patch.dict(
                    os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                fixture.configure_cloud_lanes(2)
                reader = ManualSpendingReader()
                fixture.server.scaler_reader = reader
                request = aws_gate_request(fixture)
                _ = write_config_fixture(fixture.root / "cloud_gate.conf", "# range: 1..\napi_timeout_s=30\n")
                scaler, = request.constraints.candidates
                _ = read_aws_gate_evidence(fixture, request)
                interval = fixture.server._waiting_pass_interval()  # pyright: ignore[reportPrivateUsage]
                self.assertGreater(interval, 0)

                waiting, = fixture.server.handle_request(request)
                self.assertIsInstance(waiting, wire.PlacementWait)
                waited = 0.0
                while waited + interval < 30:
                    _, check = reader.checks[-1]
                    check.set_result(changed)
                    # The answer wakes the loop, but no new check starts before one waiting pass.
                    for _ in range(3):
                        _ = fixture.run_pass()
                    self.assertTrue(reader.checks[-1][1].done())
                    self.assertEqual(fixture.server.current_assignments, {})
                    self.assertNotIn(request.episode, fixture.server.reservations)
                    eligibility = {choice.destination: choice.eligibility
                                   for choice in fixture.server.placement_eligibility[request.episode]}
                    self.assertNotIsInstance(eligibility[scaler.destination], placement.TemporaryExclusion)
                    fixture.clock.advance(interval)
                    waited += interval
                    _ = fixture.run_pass()
                    if files == "still":
                        break
                if files == "still":
                    self.assertEqual(len(reader.checks), 2)
                    _, check = reader.checks[-1]
                    check.set_result(ALLOWED_HOST)
                else:
                    self.assertEqual(len(reader.checks), int(waited / interval) + 1)
                    _, check = reader.checks[-1]
                    check.set_result(changed)
                    fixture.clock.advance(30 - waited)
                    _ = fixture.run_pass()
                    waiting, = fixture.server.handle_request(request)
                    self.assertIsInstance(waiting, wire.PlacementWait)
                    return
                _ = fixture.run_pass()
                key = fixture.server.current_assignments[request.episode]
                self.assertEqual(fixture.server.assignments[key].assignment.destination, scaler.destination)

    def test_the_spending_child_gives_the_answer_of_the_service_process(self) -> None:
        from scripts.build_queue.scaler_reading import SPENDING_UNAVAILABLE, ScalerChild, aws_gate_spending

        for daily_room in (True, False):
            with self.subTest(daily_room=daily_room), PlacementFixture() as fixture:
                with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                    _ = aws_gate_request(fixture, daily_room=daily_room)
                    now = int(fixture.clock.now())
                    expected = aws_gate_spending((), now)
                    self.assertEqual(isinstance(expected, placement.AllowedHost), daily_room)
                    child = ScalerChild(answer_limit=lambda: TEST_HANG_GUARD_SECS)
                    try:
                        woken = threading.Event()
                        self.assertEqual(child.spending((), now, woken.set).result(timeout=TEST_HANG_GUARD_SECS),
                                         expected)
                        self.assertTrue(woken.wait(TEST_HANG_GUARD_SECS))
                        # A request that does not pickle refuses the AWS gate, and the next request gets its answer.
                        unpicklable = cast("tuple[gate_dispatch.GateDispatchBinding, ...]", (threading.Lock(),))
                        refused = child.spending(unpicklable, now, lambda: None).result(timeout=TEST_HANG_GUARD_SECS)
                        assert isinstance(refused, placement.TemporaryExclusion), refused
                        self.assertTrue(refused.reason.startswith(SPENDING_UNAVAILABLE), refused)
                        self.assertEqual(child.spending((), now, lambda: None).result(timeout=TEST_HANG_GUARD_SECS),
                                         expected)
                    finally:
                        child.close()
        # A child that ends before its answer refuses the AWS gate.
        dead = ScalerChild("scripts.build_queue.no_such_provider", answer_limit=lambda: TEST_HANG_GUARD_SECS)
        try:
            failed = dead.spending((), 0, lambda: None).result(timeout=TEST_HANG_GUARD_SECS)
        finally:
            dead.close()
        assert isinstance(failed, placement.TemporaryExclusion), failed
        self.assertTrue(failed.reason.startswith(SPENDING_UNAVAILABLE), failed)

    def test_absent_scaler_grants_no_aws_place_and_makes_no_aws_call(self) -> None:
        with PlacementFixture() as fixture:
            request = aws_gate_request(fixture)
            registry = fixture.root / "build_targets.conf"
            _ = registry.write_text("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
                                    + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=on\n")
            with mock.patch("scripts.aws_target.aws_cli.AwsCli.call",
                            side_effect=AssertionError("Admission must make no AWS call")) as aws_call:
                evidence = read_aws_gate_evidence(fixture, request)
                self.assertIsInstance(evidence.eligibility, placement.FixedExclusion)
                reply, = fixture.server.handle_request(request)
                self.assertNotIsInstance(reply, wire.Assignment)
                self.assertNotIn(request.episode, fixture.server.current_assignments)
                aws_call.assert_not_called()
            local = request.local
            assert isinstance(local, wire.LocalAdmissionContext)
            self.assertFalse(gate_dispatch.gate_dispatch_binding_path(Path(local.sidecar)).exists())

    def test_aws_reading_lives_for_the_aws_call_limit(self) -> None:
        with PlacementFixture() as fixture:
            request = aws_gate_request(fixture)
            _ = write_config_fixture(fixture.root / "cloud_gate.conf", "# range: 1..\napi_timeout_s=30\n")
            key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
            timeout = cast(Callable[[placement.HostEvidenceKey], float], getattr(fixture.server, "_host_probe_timeout"))
            self.assertEqual(timeout(key), 30)
            # A reading that took 3 s is still valid when it arrives.
            started = fixture.clock.now()
            evidence = placement.FreshHostEvidence(key, started, key.configuration_generation, ALLOWED_HOST)
            fixture.server.publish_host_evidence(evidence)
            fixture.clock.advance(3)
            self.assertEqual(fixture.server.host_evidence(key), evidence)

    def assigned_gate(self, fixture: PlacementFixture, arguments: tuple[str, ...] = ("--tests-only",), *,
                      natedev: bool = False, closed_mac_lane: bool = False, automatic: bool = False,
                      ) -> tuple[wire.PlacementRequest, placement.PlacementAssignment, gate_dispatch.GateDispatchBinding]:
        request = aws_gate_request(fixture)
        request = replace(request, constraints=replace(request.constraints, command=("scripts/production/gate.py", *arguments)))
        if natedev:
            request = replace(request, route=placement_request(fixture).route, constraints=replace(request.constraints,
                candidates=(*request.constraints.candidates, local_candidate(fixture))))
        if closed_mac_lane:
            registry = fixture.root / "build_targets.conf"
            _ = write_config_fixture(registry, "targets=claude-aws,mac-linux,natedev\nlanes.mac-linux.claude_commands=0\n")
            scaler, local = request.constraints.candidates
            request = replace(request, constraints=replace(request.constraints, candidates=(scaler, mac_linux_candidate(), local)),
                profile=replace(request.profile, repo="claude_commands"))
        if automatic or closed_mac_lane:
            request = replace(request,
                identity=replace(request.identity, gate_targets=placement.GateTargets(
                    tuple(candidate.destination.target for candidate in request.constraints.candidates), ())))
        evidence = read_aws_gate_evidence(fixture, request)
        self.assertEqual(evidence.eligibility, ALLOWED_HOST)
        assignment = assignment_for(fixture, request)
        assert isinstance(request.local, wire.LocalAdmissionContext)
        binding = gate_dispatch.GateDispatchBinding.read(gate_dispatch.gate_dispatch_binding_path(Path(request.local.sidecar)))
        self.assertEqual(binding.claim, placement.assigned_claim_reference(assignment))
        self.assertEqual(binding.journal.parent, fixture.server.state_dir)
        self.assertEqual(binding.directory, fixture.root / "queue-target-state" / "aws")
        return request, assignment, binding

    def test_old_and_unknown_worker_run_words_get_no_retry(self) -> None:
        for word, arguments, named in (
            ("targeted-test", ("--affected",), False),
            ("merge-gate", ("--tests-only", "--module", "fixture/test_ok.py"), True),
            ("merge-gate", ("--tests-only",), False),
            ("unknown-word", ("--affected",), False),
        ):
            with (self.subTest(word=word, arguments=arguments), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request, assignment, binding = self.assigned_gate(fixture, arguments)
                holder = coordinator_holder(assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                journal.begin(binding, holder)
                authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                folder = fixture.root / "worker"
                folder.mkdir()
                journal.register(binding.claim, holder, folder)
                cloud_gate.save(folder / "request.json", {"mode": word, "named_modules": named,
                    "attempt": folder.name, "placement_claim": binding.claim.claim_id})
                cloud_gate.save(folder / "deployment.json", {})
                worker = mock.Mock(side_effect=AssertionError("The worker must make no AWS call"))
                self.assertEqual(cloud_gate.execute_gate_worker(folder, worker), 0)
                worker.assert_not_called()
                reason = f"The tested commit sends the run word '{word}', which main does not read. Merge main first."
                reply = cloud_gate.read(folder / "outcome.json")
                self.assertEqual(reply["reason"], reason)
                self.assertFalse((folder / "launch.json").exists())
                # The old caller treats every noncomplete worker reply as a decline.
                old_reason = f"AWS gate took no run. {reason}"
                report = wire.ExecutionReport("report", assignment, binding.claim,
                    execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused(old_reason),
                    placement.DispatchPathSettled())
                with (mock.patch.object(gate_dispatch.GateDispatchJournal, "settle",
                                        return_value=placement.DispatchPathPending("cleanup is pending")),
                      mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True)):
                    pending, = fixture.server.handle_request(report)
                    assert isinstance(pending, wire.DispatchStatus), pending
                    self.assertEqual(pending.retry, placement.DoNotRetry(reason))
                ended, = fixture.server.handle_request(replace(report, request_id="report after cleanup"))
                assert isinstance(ended, wire.DispatchStatus), ended
                self.assertEqual(ended.state, placement.ClosedAssignment("cancelled"))
                self.assertEqual(ended.retry, placement.DoNotRetry(reason))
                claim, = fixture.server.handle_request(wire.ClaimFailure("retry", assignment, old_reason, binding.claim))
                assert isinstance(claim, wire.DispatchStatus), claim
                self.assertEqual(claim.retry, placement.DoNotRetry(reason))
                replay, = fixture.server.handle_request(request)
                assert isinstance(replay, wire.DispatchStatus), replay
                self.assertEqual((replay.assignment, replay.retry), (assignment, placement.DoNotRetry(reason)))
                self.assertNotIn(request.episode, fixture.server.current_assignments)

    def test_three_aws_declines_close_aws_for_the_wait_and_then_for_good(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture)
            wait = records.read_memory_config().remote_decline_wait_seconds
            self.assertEqual(wait, 180)
            assert isinstance(request.local, wire.LocalAdmissionContext)
            binding_path = gate_dispatch.gate_dispatch_binding_path(Path(request.local.sidecar))

            def decline(assignment: placement.PlacementAssignment, binding: gate_dispatch.GateDispatchBinding,
                        reason: str, kind: placement.DeclineKind, worker_status: str = "") -> wire.DispatchStatus:
                holder = coordinator_holder(assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                journal.begin(binding, holder)
                authorized, = fixture.server.handle_request(
                    wire.ConsumePermission(f"consume {assignment.attempt}", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                folder = fixture.root / f"worker-{assignment.attempt}"
                folder.mkdir()
                journal.register(binding.claim, holder, folder)
                if worker_status:
                    cloud_gate.save(folder / "outcome.json", {"status": worker_status, "reason": reason})
                report = wire.ExecutionReport(f"decline {assignment.attempt}", assignment, binding.claim,
                    execution_identity.ExecutionNotStarted(),
                    placement.PrelaunchRefused(f"AWS gate took no run. {reason}", kind), placement.DispatchPathSettled())
                decoded = wire.parse_request(wire.encode_request(report).encode())
                self.assertEqual(decoded, report)
                assert isinstance(decoded, wire.ExecutionReport)
                reply, = fixture.server.handle_request(decoded)
                assert isinstance(reply, wire.DispatchStatus), reply
                return reply

            for number in (1, 2):
                with self.subTest(temporary=number):
                    declined_at = fixture.clock.now()
                    reply = decline(assignment, binding, "Spot capacity is unavailable in every configured region",
                                    "temporary")
                    self.assertEqual(reply.retry, placement.RetryAt(declined_at + wait))
                    # A new AWS reading does not open AWS to the run before the wait ends.
                    fixture.clock.advance(wait - 1)
                    _ = read_aws_gate_evidence(fixture, request)
                    waiting, = fixture.server.handle_request(request)
                    self.assertIsInstance(waiting, wire.PlacementWait)
                    fixture.clock.advance(2)
                    _ = read_aws_gate_evidence(fixture, request)
                    replacement = assignment_for(fixture, request)
                    self.assertEqual(replacement.destination, assignment.destination)
                    self.assertNotEqual(replacement.attempt, assignment.attempt)
                    assignment = replacement
                    binding = gate_dispatch.GateDispatchBinding.read(binding_path)
            # Older workers save the decline kind with the result. A stack refusal ends this attempt.
            reason = "The stack allows no configured gate type; run deploy.py up"
            reply = decline(assignment, binding, reason, "temporary", gate_dispatch.AWS_CLOSED)
            self.assertEqual(reply.retry, placement.DoNotRetry(reason))
            fixture.clock.advance(wait + 1)
            _ = read_aws_gate_evidence(fixture, request)
            ended, = fixture.server.handle_request(request)
            assert isinstance(ended, wire.DispatchStatus), ended
            self.assertEqual((ended.reason, ended.retry), (reason, placement.DoNotRetry(reason)))
            self.assertNotIn(request.episode, fixture.server.current_assignments)

    def test_aws_settings_refusal_ends_the_attempt(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            _, assignment, binding = self.assigned_gate(fixture)
            holder = coordinator_holder(assignment)
            gate_dispatch.GateDispatchJournal(binding.journal).begin(binding, holder)
            authorized, = fixture.server.handle_request(
                wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            reason = "AWS gate took no run. The stack allows no configured gate type; run deploy.py up"
            report = wire.ExecutionReport("settings", assignment, binding.claim, execution_identity.ExecutionNotStarted(),
                placement.PrelaunchRefused(reason, "aws_closed"), placement.DispatchPathSettled())
            reply, = fixture.server.handle_request(report)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertIsInstance(reply.retry, placement.DoNotRetry)

    def test_an_aws_decline_holds_natedev_until_aws_is_off_or_the_run_ends(self) -> None:
        kinds: tuple[placement.DeclineKind, ...] = ("temporary", "aws_closed", "run_ends")
        for kind in kinds:
            with (self.subTest(kind=kind), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request, assignment, binding = self.assigned_gate(fixture, natedev=True)
                holder = coordinator_holder(assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                journal.begin(binding, holder)
                authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                reason = "AWS gate took no run. fixture decline"
                outcome = (placement.AttemptCancelled(reason) if kind == "run_ends"
                           else placement.PrelaunchRefused(reason, kind))
                report = wire.ExecutionReport("decline", assignment, binding.claim, execution_identity.ExecutionNotStarted(),
                    outcome, placement.DispatchPathSettled(), aws_run_word_refused=kind == "run_ends")
                _ = fixture.server.handle_request(report)
                _ = read_aws_gate_evidence(fixture, request)
                reply, = fixture.server.handle_request(request)
                if kind == "run_ends":
                    assert isinstance(reply, wire.DispatchStatus), reply
                    self.assertEqual((reply.reason, reply.retry), (reason, placement.DoNotRetry(reason)))
                    continue
                assert isinstance(reply, wire.PlacementWait), reply
                local = local_candidate(fixture).destination
                self.assertIn(placement.CandidateEligibility(local,
                    placement.TemporaryExclusion(AWS_FIRST_REASON)), reply.eligibility)
                _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
                granted, = fixture.server.handle_request(request)
                assert isinstance(granted, wire.LocalPlacementGranted), granted
                self.assertEqual(granted.assignment.destination, local)

    def test_switch_off_at_launch_keeps_the_run_waiting(self) -> None:
        for saved_worker_status in (False, True):
            with (self.subTest(saved_worker_status=saved_worker_status), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request, assignment, binding = self.assigned_gate(fixture, automatic=True)
                holder = coordinator_holder(assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                journal.begin(binding, holder)
                authorized, = fixture.server.handle_request(
                    wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                registry = fixture.root / "build_targets.conf"
                _ = write_config_fixture(registry, "enabled.claude-aws=off\n")
                reason = placement.CLOUD_GATE_OFF_REASON
                kind: placement.DeclineKind = "aws_closed"
                if saved_worker_status:
                    kind = "temporary"
                    worker = fixture.root / "worker-switch-off"
                    worker.mkdir()
                    journal.register(binding.claim, holder, worker)
                    cloud_gate.save(worker / "outcome.json", {"status": gate_dispatch.AWS_CLOSED, "reason": reason})
                report = wire.ExecutionReport("switch-off", assignment, binding.claim,
                    execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused(reason, kind),
                    placement.DispatchPathSettled())
                reply, = fixture.server.handle_request(report)
                assert isinstance(reply, wire.DispatchStatus), reply
                self.assertEqual(reply.retry, placement.RetryAt(fixture.clock.now()
                    + records.read_memory_config().remote_decline_wait_seconds))
                _ = write_config_fixture(registry, "enabled.claude-aws=on\n")
                again, = fixture.server.handle_request(request)
                assert isinstance(again, wire.PlacementWait), again
                self.assertEqual(again.since, request.since)

    def test_aws_declines_keep_the_place_until_aws_is_off_and_a_lane_opens(self) -> None:
        cases: tuple[tuple[placement.DeclineKind, str], ...] = (
            ("aws_closed", "The AWS scaler is off"),
            ("aws_closed", "The Spot interruption retry limit is reached"),
            ("temporary", "Spot capacity is unavailable in every configured region"),
            ("temporary", "AWS daily limit reached"),
        )
        for kind, reason in cases:
            with (self.subTest(reason=reason), PlacementFixture() as fixture, mock.patch.dict(
                    os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request, assignment, binding = self.assigned_gate(fixture, natedev=True, closed_mac_lane=True)
                registry = fixture.root / "build_targets.conf"
                _ = write_config_fixture(registry, "lanes.natedev.claude_commands=0\n")
                holder = coordinator_holder(assignment)
                gate_dispatch.GateDispatchJournal(binding.journal).begin(binding, holder)
                authorized, = fixture.server.handle_request(
                    wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                declined_at = fixture.clock.now()
                report = wire.ExecutionReport("decline", assignment, binding.claim, execution_identity.ExecutionNotStarted(),
                    placement.PrelaunchRefused(reason, kind), placement.DispatchPathSettled())
                settled, = fixture.server.handle_request(report)
                assert isinstance(settled, wire.DispatchStatus), settled
                self.assertEqual(settled.retry, placement.RetryAt(declined_at
                    + records.read_memory_config().remote_decline_wait_seconds))
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.since, request.since)
                view, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(view, wire.ViewReply), view
                row = next(row for row in view.reading.view.waiting if row.pid == request.owner.pid)
                reasons = memory_feed.waiting_candidate_reasons(row)
                self.assertIn(reason, reasons)
                self.assertIn(f"mac-linux: {AWS_FIRST_REASON}", reasons)
                self.assertIn(f"natedev: {AWS_FIRST_REASON}", reasons)

                with self.subTest(scaler_switch="off"):
                    _ = write_config_fixture(registry, "enabled.claude-aws=off\n")
                    switched_off, = fixture.server.handle_request(request)
                    assert isinstance(switched_off, wire.PlacementWait), switched_off
                    view, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(view, wire.ViewReply), view
                    row = next(row for row in view.reading.view.waiting if row.pid == request.owner.pid)
                    reasons = memory_feed.waiting_candidate_reasons(row)
                    self.assertIn("claude-aws: the target is off", reasons)
                    self.assertIn("mac-linux: the guest is off", reasons)
                    self.assertIn("natedev: repository lane is closed", reasons)
                    self.assertNotIn(reason, reasons)
                _ = write_config_fixture(registry, "enabled.claude-aws=on\n")
                _ = write_config_fixture(registry, "lanes.natedev.claude_commands=1\n")
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.since, request.since)

                _ = write_config_fixture(registry, "enabled.claude-aws=off\n")
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.LocalPlacementGranted), reply
                self.assertEqual(reply.assignment.destination, local_candidate(fixture).destination)
                self.assertEqual(reply.assignment.since, request.since)
                fixture.restart()
                saved = fixture.server.assignments[fixture.server.current_assignments[request.episode]]
                scaler = next(candidate for candidate in saved.placement_candidates
                              if candidate.destination == assignment.destination)
                self.assertEqual(scaler.eligibility, placement.TemporaryExclusion("the target is off"))

    def test_the_gate_process_sends_the_decline_kind(self) -> None:
        kinds: tuple[placement.DeclineKind, ...] = ("temporary", "aws_closed", "run_ends")
        for kind in kinds:
            with (self.subTest(kind=kind), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                _, assignment, binding = self.assigned_gate(fixture)
                dispatch = cloud_gate_run.AssignedCloudGate(binding, coordinator_holder(assignment),
                                                        cloud_gate.CloudDeclined("fixture decline", kind))
                sent: list[wire.ExecutionReport] = []

                def report_execution(report: wire.ExecutionReport) -> None:
                    sent.append(report)

                with (mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", return_value="no launch"),
                      mock.patch.object(client, "report_execution", side_effect=report_execution)):
                    self.assertEqual(cloud_gate_run.report_assigned_gate(assignment, dispatch), "no launch")
                report, = sent
                if kind == "run_ends":
                    expected = (placement.AttemptCancelled("fixture decline"), True)
                else:
                    expected = (placement.PrelaunchRefused("AWS gate took no run. fixture decline", kind), False)
                self.assertEqual((report.outcome, report.aws_run_word_refused), expected)

    def test_aws_worker_refusal_reaches_the_caller_while_the_ledger_is_unavailable(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}),
              mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True)):
            request, assignment, binding = self.assigned_gate(fixture, ("--affected",))
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            folder = fixture.root / "worker"
            folder.mkdir()
            journal.register(binding.claim, holder, folder)
            reason = "The tested commit sends the run word 'targeted-test', which main does not read. Merge main first."
            cloud_gate.save(folder / "outcome.json", {"status": gate_dispatch.RUN_WORD_REFUSED, "reason": reason})
            _ = aws_ledger.CostLedger(binding.directory).path.write_text("Invalid ledger\n")
            report = wire.ExecutionReport("report", assignment, binding.claim,
                execution_identity.ExecutionEvidenceUnavailable("AWS gate dispatch", fixture.clock.now()),
                placement.AttemptDeclined(reason), placement.DispatchPathPending("ledger unavailable"))
            _ = fixture.server.handle_request(report)
            self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(assignment))[0], wire.Ok)
            for attempt in ("place again", "replay"):
                with self.subTest(attempt=attempt):
                    reply, = fixture.server.handle_request(request)
                    assert isinstance(reply, wire.DispatchStatus), reply
                    self.assertEqual((reply.assignment, reply.state, reply.reason, reply.retry),
                        (assignment, placement.CurrentAssignment(), reason, placement.DoNotRetry(reason)))
                    self.assertIsInstance(reply.permission, placement.PermissionConsumed)
                    _ = fixture.server.handle_request(wire.CancelPlacement("cancel", request.episode, request.owner,
                        "the caller left before first-step admission"))
            self.assertIn(assignment.episode, fixture.server.current_assignments)
            self.assertEqual(journal.read().state, "prelaunch")

    def test_aws_settlement_reads_a_worker_refusal_saved_after_its_first_journal_read(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture, ("--affected",))
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            folder = fixture.root / "worker"
            folder.mkdir()
            reason = "The tested commit sends the run word 'targeted-test', which main does not read. Merge main first."
            settle = gate_dispatch.GateDispatchJournal.settle

            def settle_after_refusal(journal: gate_dispatch.GateDispatchJournal, claim: placement.ProviderClaimReference,
                                     holder: placement.ClaimHolderIdentity
                                     ) -> gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending:
                journal.register(claim, holder, folder)
                cloud_gate.save(folder / "outcome.json", {"status": gate_dispatch.RUN_WORD_REFUSED, "reason": reason})
                return settle(journal, claim, holder)

            report = wire.ExecutionReport("decline", assignment, binding.claim,
                execution_identity.ExecutionEvidenceUnavailable("AWS gate dispatch", fixture.clock.now()),
                placement.AttemptDeclined("The worker reply is unavailable"),
                placement.DispatchPathPending("launch settlement is pending"))
            with mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", settle_after_refusal):
                reply, = fixture.server.handle_request(report)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual((reply.state, reply.retry),
                             (placement.ClosedAssignment("cancelled"), placement.DoNotRetry(reason)))
            self.assertEqual(journal.read().state, "no launch")
            replay, = fixture.server.handle_request(request)
            assert isinstance(replay, wire.DispatchStatus), replay
            self.assertEqual((replay.assignment, replay.reason, replay.retry),
                             (assignment, reason, placement.DoNotRetry(reason)))

    def test_aws_candidate_refusal_survives_pending_settlement(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture)
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            reason = cloud_gate_run.old_candidate_reason(SuiteMode.GATE)
            path = placement.DispatchPathPending("launch settlement is pending")
            dispatch = cloud_gate_run.AssignedCloudGate(binding, holder, cloud_gate.CloudDeclined(reason, "run_ends"))

            def report_execution(report: wire.ExecutionReport) -> wire.DispatchStatus:
                decoded = wire.parse_request(wire.encode_request(report).encode())
                assert isinstance(decoded, wire.ExecutionReport), decoded
                self.assertTrue(decoded.aws_run_word_refused)
                reply, = fixture.server.handle_request(decoded)
                assert isinstance(reply, wire.DispatchStatus), reply
                return reply

            with (mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", return_value=path),
                  mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True),
                  mock.patch.object(client, "report_execution", side_effect=report_execution)):
                self.assertEqual(cloud_gate_run.report_assigned_gate(assignment, dispatch), path)
                pending, = fixture.server.handle_request(request)
                assert isinstance(pending, wire.DispatchStatus), pending
                self.assertEqual((pending.state, pending.reason, pending.retry),
                    (placement.CurrentAssignment(), reason, placement.DoNotRetry(reason)))
                self.assertIn(assignment.episode, fixture.server.current_assignments)
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual((reply.state, reply.reason, reply.retry),
                (placement.ClosedAssignment("cancelled"), reason, placement.DoNotRetry(reason)))
            self.assertEqual(journal.read().state, "no launch")
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)

    def test_aws_settlement_request_saves_the_worker_refusal_before_restart(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture, ("--affected",))
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            folder = fixture.root / "worker"
            folder.mkdir()
            journal.register(binding.claim, holder, folder)
            path = folder / "outcome.json"
            cloud_gate.save(path, {})
            reason = (f"The AWS worker result at {path} is unreadable: status: expected nonempty text. "
                      "The queue gives no replacement.")
            pending = placement.DispatchPathPending("launch settlement is pending")
            with (mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", return_value=pending),
                  mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True)):
                self.assertEqual(fixture.server.handle_request(wire.SettlementRequest(assignment)), [wire.Ok()])
                key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                saved = admission_state.read_state(fixture.state_dir).assignments[key]
                self.assertEqual((saved.aws_refusal, saved.state, saved.retry),
                    ("worker", placement.CurrentAssignment(), placement.DoNotRetry(reason)))

            cloud_gate.save(path, {"status": "fallback", "reason": "The worker declined"})
            fixture.restart()
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual((reply.assignment, reply.state, reply.reason, reply.retry),
                (assignment, placement.ClosedAssignment("cancelled"), reason, placement.DoNotRetry(reason)))
            self.assertEqual(journal.read().state, "no launch")
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)

    def test_aws_cancel_with_the_default_retry_reason_uses_normal_settlement(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture)
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            folder = fixture.root / "worker"
            folder.mkdir()
            journal.register(binding.claim, holder, folder)
            cancel = wire.CancelPlacement("cancel", request.episode, request.owner, "attempt is not settled")
            pending = placement.DispatchPathPending("launch settlement is pending")
            with (mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", return_value=pending),
                  mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True)):
                reply, = fixture.server.handle_request(cancel)
                assert isinstance(reply, wire.DispatchStatus), reply
                self.assertEqual(reply.state, placement.CurrentAssignment())
                waiting, = fixture.server.handle_request(request)
                self.assertIsInstance(waiting, wire.PlacementWait)

            replay, = fixture.server.handle_request(request)
            assert isinstance(replay, wire.DispatchStatus), replay
            self.assertEqual((replay.assignment, replay.state, replay.reason, replay.retry),
                (assignment, placement.ClosedAssignment("cancelled"), "no launch", placement.DoNotRetry("no launch")))
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)

    def test_aws_gate_gives_a_final_refusal_for_an_unreadable_worker_result(self) -> None:
        for result, error in (("missing", ""), ("read error", "Is a directory"),
                ("invalid JSON", "Expecting property name"), ("missing status", "status: expected nonempty text"),
                ("missing refusal reason", "reason: expected nonempty text")):
            with (self.subTest(result=result), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request, assignment, binding = self.assigned_gate(fixture, ("--affected",))
                holder = coordinator_holder(assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                journal.begin(binding, holder)
                authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                folder = fixture.root / "worker"
                folder.mkdir()
                journal.register(binding.claim, holder, folder)
                path = folder / "outcome.json"
                if result == "read error":
                    path.mkdir()
                elif result == "invalid JSON":
                    _ = path.write_text("{")
                elif result == "missing status":
                    cloud_gate.save(path, {})
                elif result == "missing refusal reason":
                    cloud_gate.save(path, {"status": gate_dispatch.RUN_WORD_REFUSED})

                old_reason = "AWS gate took no run. The scaler service has no final result"
                report = wire.ExecutionReport("legacy report", assignment, binding.claim,
                    execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused(old_reason),
                    placement.DispatchPathSettled())
                reply, = fixture.server.handle_request(report)
                assert isinstance(reply, wire.DispatchStatus), reply
                self.assertEqual(journal.read().state, "no launch")
                if result == "missing":
                    self.assertEqual(reply.state, placement.ClosedAssignment(old_reason))
                    self.assertIsInstance(reply.retry, placement.RetryAt)
                    continue

                self.assertEqual(reply.state, placement.ClosedAssignment("cancelled"))
                assert isinstance(reply.retry, placement.DoNotRetry), reply
                reason = reply.retry.reason
                self.assertTrue(reason.startswith(f"The AWS worker result at {path} is unreadable: "), reason)
                self.assertIn(error, reason)
                self.assertTrue(reason.endswith(". The queue gives no replacement."), reason)
                self.assertNotIn(request.episode, fixture.server.current_assignments)
                if result == "read error":
                    path.rmdir()
                cloud_gate.save(path, {"status": "fallback", "reason": old_reason})
                claim, = fixture.server.handle_request(wire.ClaimFailure("retry", assignment, old_reason, binding.claim))
                assert isinstance(claim, wire.DispatchStatus), claim
                self.assertEqual(claim.retry, placement.DoNotRetry(reason))
                replay, = fixture.server.handle_request(request)
                assert isinstance(replay, wire.DispatchStatus), replay
                self.assertEqual((replay.assignment, replay.state, replay.reason, replay.retry),
                    (assignment, placement.ClosedAssignment("cancelled"), reason, placement.DoNotRetry(reason)))

    def test_aws_gate_releases_the_claim_for_an_unreadable_result_when_the_launch_ends(self) -> None:
        for launch_ended in (True, False):
            with (self.subTest(launch_ended=launch_ended), PlacementFixture() as fixture,
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}),
                  mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True)):
                request, assignment, _ = self.assigned_gate(fixture)
                binding, folder = scaler_launch(fixture, request, assignment)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                authorized, = fixture.server.handle_request(consume_permission("launch", assignment, binding.claim))
                self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                path = folder / "outcome.json"
                cloud_gate.save(path, {})
                reason = (f"The AWS worker result at {path} is unreadable: status: expected nonempty text. "
                          "The queue gives no replacement.")
                book = aws_ledger.CostLedger(binding.directory)
                termination = aws_ledger.GateTerminated(int(fixture.clock.now()), "i-fixture")
                if launch_ended:
                    book.resolve_gate(folder.name, termination)
                    outcome = placement.AttemptCancelled("The caller has no verdict")
                    dispatch_path = placement.DispatchPathSettled()
                else:
                    outcome = placement.AttemptDeclined("The caller has no verdict")
                    dispatch_path = placement.DispatchPathPending("The launch is still open")
                report = wire.ExecutionReport("legacy report", assignment, binding.claim,
                    execution_identity.ExecutionEvidenceUnavailable("AWS gate dispatch", fixture.clock.now()),
                    outcome, dispatch_path)
                _ = fixture.server.handle_request(report)
                if not launch_ended:
                    pending, = fixture.server.handle_request(request)
                    assert isinstance(pending, wire.DispatchStatus), pending
                    self.assertEqual((pending.state, pending.reason, pending.retry),
                        (placement.CurrentAssignment(), reason, placement.DoNotRetry(reason)))
                    self.assertIn(assignment.episode, fixture.server.current_assignments)
                    cloud_gate.save(path, {"status": "fallback", "reason": "The worker declined"})
                    book.resolve_gate(folder.name, termination)

                replay, = fixture.server.handle_request(request)
                assert isinstance(replay, wire.DispatchStatus), replay
                self.assertEqual((replay.assignment, replay.state, replay.reason, replay.retry),
                    (assignment, placement.ClosedAssignment("cancelled"), reason, placement.DoNotRetry(reason)))
                self.assertEqual(journal.read().state, "launch ended")
                self.assertNotIn(assignment.episode, fixture.server.current_assignments)

    def test_cancelled_aws_gate_without_a_launch_keeps_the_final_reason(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
            request, assignment, binding = self.assigned_gate(fixture)
            holder = coordinator_holder(assignment)
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            journal.begin(binding, holder)
            authorized, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
            self.assertEqual(authorized, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
            reason = cloud_gate_run.old_candidate_reason(SuiteMode.GATE)
            ended, = fixture.server.handle_request(wire.ExecutionReport("report", assignment, binding.claim,
                execution_identity.ExecutionNotStarted(), placement.AttemptCancelled(reason), placement.DispatchPathSettled()))
            assert isinstance(ended, wire.DispatchStatus), ended
            self.assertEqual(ended.state, placement.ClosedAssignment("cancelled"))
            self.assertEqual(ended.retry, placement.DoNotRetry(reason))
            replay, = fixture.server.handle_request(request)
            assert isinstance(replay, wire.DispatchStatus), replay
            self.assertEqual((replay.assignment, replay.retry), (assignment, placement.DoNotRetry(reason)))

    def test_consumed_aws_gate_shows_its_module_counter_in_the_queue_view(self) -> None:
        with PlacementFixture() as fixture:
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                request, assignment, binding = self.assigned_gate(fixture)
                owner = request.owner
                holder = placement.ClaimHolderIdentity(owner.host, owner.pid, owner.start_time)
                gate_dispatch.GateDispatchJournal(binding.journal).begin(binding, holder)
                reply, = fixture.server.handle_request(
                    wire.ConsumePermission("consume", assignment, binding.claim, holder))
                self.assertEqual(reply, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                assert isinstance(request.local, wire.LocalAdmissionContext)
                for counter in (progress_profile.NoCounter(), progress_profile.ProgressCounter("modules", 7, 12)):
                    with self.subTest(counter=counter):
                        if isinstance(counter, progress_profile.ProgressCounter):
                            progress_profile.publish_counter(Path(request.local.sidecar), counter)
                        _ = fixture.run_pass()
                        view, = fixture.server.handle_request(wire.ViewRequest())
                        assert isinstance(view, wire.ViewReply)
                        step, = [step for step in view.reading.view.running
                                 if step.assignment_host == assignment.destination.host]
                        self.assertEqual(step.counter, counter)

    def test_dead_caller_after_prelaunch_closes_without_a_launch(self) -> None:
        for consumed in (True, False):
            with self.subTest(consumed=consumed), PlacementFixture() as fixture:
                with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                    request, assignment, binding = self.assigned_gate(fixture)
                    owner = request.owner
                    holder = placement.ClaimHolderIdentity(owner.host, owner.pid, owner.start_time)
                    journal = gate_dispatch.GateDispatchJournal(binding.journal)
                    journal.begin(binding, holder)
                    if consumed:
                        reply, = fixture.server.handle_request(
                            wire.ConsumePermission("consume", assignment, binding.claim, holder))
                        self.assertEqual(reply, wire.FirstAuthorization(assignment, binding.claim, item=records.MISSING_ITEM))
                    fixture.proc.kill(wire.Owner(owner.pid, owner.start_time))
                    fixture.restart()
                    _ = fixture.server.run_pass()
                    self.assertNotIn(assignment.episode, fixture.server.current_assignments)
                    key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                    report = fixture.server.assignments[key].terminal_report
                    assert isinstance(report, placement.TerminalAttemptReport)
                    self.assertEqual(report.outcome, placement.AttemptCancelled("no launch"))
                    self.assertEqual(report.path, placement.DispatchPathSettled())
                    self.assertEqual(journal.read().state, "no launch")
                    self.assertEqual(aws_ledger.CostLedger(binding.directory).read_snapshot().gate_reservations, [])

    def test_disabling_the_scaler_after_grant_refuses_launch_permission(self) -> None:
        with PlacementFixture() as fixture:
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                request, assignment, binding = self.assigned_gate(fixture)
                holder = placement.ClaimHolderIdentity(request.owner.host, request.owner.pid, request.owner.start_time)
                gate_dispatch.GateDispatchJournal(binding.journal).begin(binding, holder)
                _ = write_config_fixture(binding.registry, "enabled.claude-aws=off\n")

                reply, = fixture.server.handle_request(wire.ConsumePermission("consume", assignment, binding.claim, holder))
                assert isinstance(reply, wire.DispatchStatus)
                self.assertEqual(reply.permission, placement.PermissionAvailable())
                self.assertIn("The AWS scaler is off", reply.reason)

    def test_unused_grant_checks_the_registry_on_replay(self) -> None:
        for change, automatic in (("disabled", False), ("removed", False), ("disabled", True)):
            with self.subTest(change=change, automatic=automatic), PlacementFixture() as fixture:
                with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                    request, assignment, binding = self.assigned_gate(fixture, automatic=automatic)
                    _ = write_config_fixture(binding.registry,
                        "enabled.claude-aws=off\n" if change == "disabled" else "targets=natedev\n")
                    reply, = fixture.server.handle_request(request)
                    self.assertNotIsInstance(reply, wire.Assignment)
                    self.assertNotIn(assignment.episode, fixture.server.current_assignments)
                    if automatic:
                        assert isinstance(reply, wire.PlacementWait), reply
                        self.assertEqual(reply.since, assignment.since)
                        _ = write_config_fixture(binding.registry, "enabled.claude-aws=on\n")
                        fixture.clock.advance(1)
                        _ = read_aws_gate_evidence(fixture, request)
                        replacement = assignment_for(fixture, request)
                        self.assertEqual(replacement.since, assignment.since)
                        self.assertNotEqual(replacement.attempt, assignment.attempt)

    def test_caller_uses_the_queue_journal_with_a_different_aws_state_root(self) -> None:
        from scripts.aws_target import cloud_gate_run

        with PlacementFixture() as fixture:
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")}):
                request, assignment, binding = self.assigned_gate(fixture)
            assert isinstance(request.local, wire.LocalAdmissionContext)
            caller_root = fixture.root / "caller-target-state"
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(caller_root),
                                             "HOME": str(caller_root),
                                             "BUILDLOG_PLACEMENT_SIDECAR": request.local.sidecar}):
                dispatch = cloud_gate_run.begin_assigned_gate(assignment)
            self.assertEqual(dispatch.binding, binding)
            self.assertEqual(dispatch.journal.read().binding.directory, binding.directory)
            self.assertEqual(dispatch.binding.account_settings, account_fixture_path(fixture.root))
            self.assertFalse(caller_root.exists())


class PlacementTests(unittest.TestCase):
    def test_invalid_guest_index_keeps_the_guest_and_scaler_busy(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(
                  settlement=mock.Mock(return_value=placement.Pending("guest end unproven"))))):
            fixture.configure_cloud_lanes(1)
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            cloud = register_scaler(fixture)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            self.assertIsInstance(consume_guest_permission(fixture, guest, holder)[0], wire.FirstAuthorization)
            guest_key = execution_identity.attempt_key(guest.episode, guest.attempt)
            scaler = replace(guest, attempt="fe", destination=cloud.destination)
            scaler_key = execution_identity.attempt_key(scaler.episode, scaler.attempt)
            state = admission_state.read_state(fixture.state_dir)
            state.assignments[scaler_key] = records.SavedPlacementAssignment(scaler)
            state.current_assignments[guest.episode] = "missing"
            _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))

            sent = threading.Event()
            messages: list[tuple[str, str]] = []

            def send(recipient: str, message: str) -> bool:
                messages.append((recipient, message))
                sent.set()
                return True

            with (redirect_stderr(io.StringIO()) as warnings,
                  mock.patch.object(admission_alerts, "send_admission_alert", side_effect=send, create=True)):
                fixture.restart()
                self.assertEqual(fixture.server.current_assignments, {})
                self.assertIsInstance(fixture.server.assignments[guest_key].state, placement.CurrentAssignment)
                self.assertIsInstance(fixture.server.assignments[scaler_key].state, placement.CurrentAssignment)
                other = replace(placement_request(fixture), constraints=replace(request.constraints, candidates=(cloud,)))
                _ = publish_candidate(fixture, other)
                wait, = fixture.server.handle_request(other)
                assert isinstance(wait, wire.PlacementWait), wait
                self.assertEqual(wait.eligibility[0].eligibility, placement.TemporaryExclusion("cloud slots full"))
                LauncherHangGuard("Send startup alert").event(sent)
            startup, = [line for line in warnings.getvalue().splitlines() if "queue unit: run" in line]
            self.assertIn(guest_key, startup)
            self.assertIn(scaler_key, startup)
            command = f"-m scripts.build_targets.mac_linux --reconcile-end {shlex.quote(guest.episode)} {int(guest.attempt, 16)}"
            self.assertIn(f"{command})", startup)
            self.assertEqual(messages, [(BUILD_QUEUE_ADDRESS, startup)])

    def test_guest_recovery_command_names_the_service_state_root(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(admission_alerts, "send_admission_alert", return_value=True)):
            root = fixture.root / "target state"
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(root)}):
                request = mac_linux_and_natedev_request(fixture, natedev=False)
                _ = publish_candidate(fixture, request)
                guest = assignment_for(fixture, request)
                holder = guest_gate(fixture, guest)
                self.assertIsInstance(consume_guest_permission(fixture, guest, holder)[0], wire.FirstAuthorization)
                state = admission_state.read_state(fixture.state_dir)
                state.current_assignments[guest.episode] = "missing"
                _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))

                with redirect_stderr(io.StringIO()) as warnings:
                    fixture.restart()
            python = str(Path(service.__file__).resolve().parents[1] / "lib/py")
            command = ["env", f"BUILD_TARGETS_STATE_DIR={root}", python, "-m", "scripts.build_targets.mac_linux",
                       "--reconcile-end", guest.episode, str(int(guest.attempt, 16))]
            self.assertIn(f"queue unit: run {shlex.join(command)})", warnings.getvalue())

    def test_startup_requires_manual_recovery_for_two_consumed_guests(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        reconcile = mock.Mock()
        provider = mock.Mock(spec=["settlement", "reconcile_unproven"], settlement=settle, reconcile_unproven=reconcile)
        sent = threading.Event()

        def send(_recipient: str, _message: str) -> bool:
            sent.set()
            return True

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=provider),
              mock.patch.object(admission_alerts, "send_admission_alert", side_effect=send, create=True)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorized, wire.FirstAuthorization)
            episode = guest.episode
            first = execution_identity.attempt_key(episode, guest.attempt)
            other = replace(guest, attempt="fe")
            second = execution_identity.attempt_key(episode, other.attempt)
            state = admission_state.read_state(fixture.state_dir)
            claim = replace(authorized.claim, attempt=other.attempt)
            state.assignments[second] = replace(state.assignments[first], assignment=other, provider=claim)
            _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))

            with redirect_stderr(io.StringIO()) as warnings:
                fixture.restart()
                LauncherHangGuard("Send startup alert").event(sent)
            startup, = [line for line in warnings.getvalue().splitlines() if "queue unit: run" in line]
            self.assertIn(first, startup)
            self.assertIn(second, startup)
            self.assertEqual(fixture.server.current_assignments, {episode: first})
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            self.assertCountEqual(settle.call_args_list, [
                mock.call(episode, int(guest.attempt, 16), legacy_holder_ended=False),
                mock.call(episode, int(other.attempt, 16), legacy_holder_ended=False)])
            reconcile.assert_not_called()

            waiting = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, waiting)
            reply, = fixture.server.handle_request(waiting)
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(reply.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))

    def test_unindexed_scaler_alerts_the_duty_holder_and_keeps_its_settlement_probe(self) -> None:
        reconcile = mock.Mock()
        provider = mock.Mock(spec=service.CloudGateProvider, reconcile_dispatch=reconcile)
        sent = threading.Event()

        def send(_recipient: str, _message: str) -> bool:
            sent.set()
            return True

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "scaler_provider", return_value=provider),
              mock.patch.object(admission_alerts, "send_admission_alert", side_effect=send) as alert):
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, folder = scaler_launch(fixture, request, assignment)
            self.assertIsInstance(fixture.server.handle_request(consume_permission(
                "launch", assignment, binding.claim))[0], wire.FirstAuthorization)
            fixture.proc.kill(wire.Owner(assignment.owner.pid, assignment.owner.start_time))
            attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            state = admission_state.read_state(fixture.state_dir)
            state.current_assignments[assignment.episode] = "missing"
            del state.placement_requests[assignment.episode]
            _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))
            with redirect_stderr(io.StringIO()) as warnings:
                fixture.restart()

            with self.subTest(check="startup message"):
                startup, = [line for line in warnings.getvalue().splitlines() if "queue unit: run" in line]
                self.assertIn(attempt, startup)
                python = Path(service.__file__).resolve().parents[1] / "lib/py"
                command = shlex.join((str(python), "-m", "scripts.aws_target.cloud_gate", "--reconcile",
                                      "--directory", str(fixture.root / ".local/state/build-targets/aws")))
                self.assertIn(f"{attempt!r} (ledger-wide cleanup, queue unit: run {command})", startup)
                LauncherHangGuard("Send startup alert").event(sent)
                alert.assert_called_once_with(BUILD_QUEUE_ADDRESS, startup)

            with self.subTest(check="settlement probe"):
                worker = fixture.server.host_targets.get(("scaler", assignment.destination.target))
                self.assertIsInstance(worker, ManualEvidenceWorker)
                assert isinstance(worker, ManualEvidenceWorker)
                self.assertIn(attempt, worker.dispatch_probes)
                self.assertEqual(worker.dispatch_probes[attempt].saved.assignment, assignment)
                _ = worker.probe_next()
                self.assertIsInstance(worker.dispatch_observations[attempt].result, placement.DispatchPathPending)
                reconcile.assert_not_called()
                confirm_scaler_absent(binding, folder, fixture.clock.now())
                _ = worker.probe_next()
                self.assertIsInstance(worker.dispatch_observations[attempt].result, placement.DispatchPathSettled)
                _ = fixture.run_pass()
                reconcile.assert_not_called()
                self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)

    def test_indexed_guest_retains_fallback_settlement_probe(self) -> None:
        settle = mock.Mock(return_value=placement.Settled())
        provider = mock.Mock(spec=["settlement"], settlement=settle)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=provider)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            self.assertIsInstance(consume_guest_permission(fixture, guest, guest_gate(fixture, guest))[0],
                                  wire.FirstAuthorization)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            with mock.patch.object(fixture.server, "host_evidence_key", side_effect=ValueError("settings missing")):
                _ = fixture.run_pass()
                worker = fixture.server.host_targets[("ssh", guest.destination.target)]
                assert isinstance(worker, ManualEvidenceWorker)
                fallback = worker.probe_next()
                self.assertEqual(fallback.configuration_generation, "")
                _ = fixture.run_pass()
                self.assertIsInstance(fixture.server.assignments[attempt].state, placement.CurrentAssignment)
                fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
                _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)
            self.assertNotIn(fallback, fixture.server.host_readers)
            settle.assert_called_once_with(guest.episode, int(guest.attempt, 16), legacy_holder_ended=False)

    def test_persist_keeps_one_episode_file_for_each_placement_request(self) -> None:
        # L3203: a verify waiter watches its own episode file, not each state.json write.
        with PlacementFixture(private_child_starts=True) as fixture:
            folder = fixture.state_dir / "episodes"
            fixture.hold_starts()
            waiting = placement_request(fixture)
            waiting = replace(waiting, constraints=replace(waiting.constraints, candidates=(local_candidate(fixture),)))
            self.assertIsInstance(fixture.server.handle_request(waiting)[0], wire.PlacementWait)
            fixture.server.persist()
            self.assertRegex((folder / waiting.episode).read_text(), r"\Awaiting\b[^\n]*\n\Z")
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            destination = assignment_for(fixture, request).destination
            fixture.server.persist()
            self.assertEqual((folder / request.episode).read_text(),
                             f"available {destination.provider} {destination.target}\n")
            stray = folder / "ended-episode"
            _ = stray.write_text("waiting\n")
            fixture.restart()
            fixture.server.persist()
            self.assertFalse(stray.exists())
            del fixture.server.placement_requests[waiting.episode]
            fixture.server.persist()
            self.assertEqual(sorted(path.name for path in folder.iterdir()), [request.episode])

    def test_an_episode_line_changes_only_when_the_wait_changes(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            fixture.free(0)
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            path = fixture.state_dir / "episodes" / request.episode
            _ = fixture.server.handle_request(request)
            _ = fixture.run_pass()
            line, written = path.read_text(), path.stat().st_mtime_ns
            self.assertEqual(line, "waiting memory\n")
            for free in (GIB, 2 * GIB, 0):
                fixture.free(free)
                fixture.clock.advance(1)
                _ = fixture.run_pass()
                fixture.server.persist()
            self.assertEqual((path.read_text(), path.stat().st_mtime_ns), (line, written),
                             "a new size or time must not change the line")
            fixture.restart()
            fixture.server.persist()
            _ = fixture.run_pass()
            self.assertEqual((path.read_text(), path.stat().st_mtime_ns), (line, written),
                             "a reload must not change the line")
            _ = fixture.server.handle_request(wire.CancelPlacement(
                "withdraw", request.episode, request.owner, "the run left"))
            fixture.server.persist()
            self.assertFalse(path.exists())

    @contextmanager
    def waiting_episode(self) -> Generator[tuple[PlacementFixture, wire.PlacementRequest, wire.PlacementWait, Path]]:
        """Give one placement that waits for memory, its reply, and its episode file."""
        with PlacementFixture(private_child_starts=True) as fixture:
            fixture.free(0)
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            _ = fixture.server.handle_request(request)
            _ = fixture.run_pass()
            path = fixture.state_dir / "episodes" / request.episode
            self.assertEqual(path.read_text(), "waiting memory\n")
            reply = fixture.server.handle_request(request)[-1]
            assert isinstance(reply, wire.PlacementWait)
            yield fixture, request, reply, path

    @staticmethod
    def with_cause(reply: wire.PlacementWait, cause: records.WaitReason) -> wire.PlacementWait:
        assert isinstance(reply.wait, wire.Wait)
        return replace(reply, wait=replace(reply.wait, reason=cause))

    def test_the_line_of_a_wait_names_its_kind_or_asks_the_run_to_ask_again(self) -> None:
        with self.waiting_episode() as (_fixture, request, reply, _path):
            assert isinstance(request.local, wire.LocalAdmissionContext) and isinstance(reply.wait, wire.Wait)
            fresh = replace(request, local=replace(request.local, fresh_test=True))
            snapshot = reply.wait.snapshot
            self.assertNotIsInstance(snapshot.decision.order_hold, records.HeldBehindHead)
            waiter = records.Waiter(pid=1, start_time="1", need=GIB, since=0.0)
            behind = replace(reply, wait=replace(reply.wait, snapshot=replace(snapshot, decision=replace(
                snapshot.decision, order_hold=records.HeldBehindHead(waiter)))))
            spacing, ready = records.StartSpacingWait(1.0), records.ReadyForAdmission()
            for name, asked, answer, line in (
                    ("memory", request, self.with_cause(reply, records.NeedsMemory()), "waiting memory"),
                    ("a hold", request, self.with_cause(reply, records.HomeHeld("unit", "a test")), "waiting memory"),
                    ("an expired estimate at the head", request, self.with_cause(reply, records.HeadAdmissionStatus(
                        snapshot.decision, GIB, 0, cause=records.EstimateExpired(0.0))), "waiting"),
                    ("a resource", request, replace(reply, wait=wire.PlacementResourceWait("mac", "busy")), "waiting mac"),
                    ("an expired estimate", request, self.with_cause(reply, records.EstimateExpired(0.0)), "waiting"),
                    ("start spacing", request, self.with_cause(reply, spacing), ""),
                    ("ready", request, self.with_cause(reply, ready), ""),
                    ("no evidence yet", request, replace(reply, wait=wire.PlacementEvidenceWait()), ""),
                    ("a fresh test", fresh, reply, "waiting"),
                    ("a fresh test in start spacing", fresh, self.with_cause(reply, spacing), "waiting"),
                    ("a fresh test behind the head", fresh, behind, "waiting memory")):
                with self.subTest(name):
                    self.assertEqual(service.episode_wait_line(asked, answer), line)

    def test_a_passing_reason_keeps_the_line_of_the_episode(self) -> None:
        with self.waiting_episode() as (fixture, _request, reply, path):
            for cause, line in ((records.StartSpacingWait(1.0), "waiting memory\n"),
                                (records.EstimateExpired(0.0), "waiting\n"),
                                (records.StartSpacingWait(1.0), "waiting\n"),
                                (records.ReadyForAdmission(), "waiting\n"),
                                (records.NeedsMemory(), "waiting memory\n")):
                with self.subTest(cause=cause), mock.patch.object(
                        fixture.server, "_placement_reply", return_value=self.with_cause(reply, cause)):
                    _ = fixture.run_pass()
                    self.assertEqual(path.read_text(), line)

    def test_an_expired_estimate_makes_the_line_bare_until_an_ask_renews_it(self) -> None:
        with self.waiting_episode() as (fixture, request, _reply, path):
            assert isinstance(request.profile, records.StepProfile)
            fixture.clock.advance(records.read_memory_config().policy.timing.estimate_refresh_seconds + 1)
            _ = fixture.run_pass()
            self.assertEqual(path.read_text(), "waiting\n")
            _ = fixture.server.handle_request(replace(request, profile=replace(
                request.profile, estimated_at=fixture.clock.now())))
            _ = fixture.run_pass()
            self.assertEqual(path.read_text(), "waiting memory\n")

    def test_a_new_build_history_makes_the_line_of_a_build_step_bare_behind_the_head(self) -> None:
        with self.waiting_episode() as (fixture, head, _reply, _path):
            lines = fixture.state_dir / "episodes"

            def behind_head(seconds: int) -> wire.PlacementRequest:
                request = placement_request(fixture, since=head.since + seconds)
                return replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))

            def renewed(request: wire.PlacementRequest) -> wire.PlacementRequest:
                assert isinstance(request.profile, records.StepProfile)
                return replace(request, profile=replace(request.profile, step="build",
                    estimated_at=fixture.clock.now(), build_history_generation=fixture.build_history_generation()))

            build, fresh = renewed(behind_head(1)), behind_head(2)
            assert isinstance(fresh.local, wire.LocalAdmissionContext)
            fresh = replace(fresh, local=replace(fresh.local, fresh_test=True))

            def assert_lines(build_line: str) -> None:
                _ = fixture.run_pass()
                self.assertEqual([(lines / request.episode).read_text() for request in (head, build, fresh)],
                                 ["waiting memory\n", build_line, "waiting memory\n"])

            for request in (build, fresh):
                _ = fixture.server.handle_request(request)
            assert_lines("waiting memory\n")
            fixture.server.build_history_generation += 1
            fixture.clock.advance(1)
            assert_lines("waiting\n")
            _ = fixture.server.handle_request(renewed(build))
            assert_lines("waiting memory\n")

    def test_a_reply_that_is_no_wait_makes_the_line_bare(self) -> None:
        with self.waiting_episode() as (fixture, _request, _reply, path):
            with mock.patch.object(fixture.server, "_placement_reply", return_value=wire.Refused("fixture refusal")):
                _ = fixture.run_pass()
            self.assertEqual(path.read_text(), "waiting\n")

    def test_an_episode_that_the_pass_skips_makes_the_line_bare(self) -> None:
        with self.waiting_episode() as (fixture, _request, _reply, path):
            with mock.patch.object(fixture.server, "_placement_waiting", return_value=False):
                _ = fixture.run_pass()
            self.assertEqual(path.read_text(), "waiting\n")

    def test_an_unusable_configuration_makes_each_waiting_line_bare(self) -> None:
        with self.waiting_episode() as (fixture, _request, _reply, path):
            write_memory_config(fixture.root / "build_admission.conf", estimate_refresh_seconds="invalid")
            self.assertIsInstance(fixture.server.run_pass(), gate.UnusableAdmissionConfiguration)
            self.assertEqual(path.read_text(), "waiting\n")

    def test_an_ask_at_half_of_the_refresh_time_keeps_the_estimate_current(self) -> None:
        with PlacementFixture() as fixture:
            fixture.free(0)
            timing = records.read_memory_config().policy.timing
            request = placement_request(fixture)
            assert isinstance(request.profile, records.StepProfile)
            profile = replace(request.profile, estimated_at=fixture.clock.now())
            request = replace(request, profile=profile,
                              constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            _ = fixture.server.handle_request(request)
            for _ask in range(3):
                fixture.clock.advance(timing.estimate_refresh_seconds // 2)
                profile = replace(profile, estimated_at=fixture.clock.now())
                _ = fixture.server.handle_request(replace(request, profile=profile))
                _ = fixture.run_pass()
                current = fixture.server.placement_requests[request.episode].profile
                assert isinstance(current, records.StepProfile)
                self.assertEqual(current.estimated_at, fixture.clock.now())

    def test_startup_drops_invalid_current_assignments(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            closed = replace(assignment, attempt="older-attempt")
            closed_key = execution_identity.attempt_key(closed.episode, closed.attempt)
            state = admission_state.read_state(fixture.state_dir)
            state.assignments[closed_key] = records.SavedPlacementAssignment(closed, placement.ClosedAssignment("completed"))
            missing_key = execution_identity.attempt_key("missing-episode", "c")
            invalid = {"missing-episode": missing_key, "wrong-episode": key}
            damaged = replace(state, current_assignments={**state.current_assignments, **invalid})
            path = fixture.state_dir / "state.json"
            _ = path.write_text(wire.encode_record(damaged))
            fixture.restart()
            self.assertTrue(fixture.socket_path.is_socket())
            self.assertEqual(fixture.server.current_assignments, state.current_assignments)
            self.assertEqual(fixture.server.assignments, state.assignments)
            saved = wire.parse_record(path.read_text(), admission_state.ServiceState)
            self.assertEqual(saved.current_assignments, state.current_assignments)
            self.assertEqual(saved.assignments, state.assignments)

    def test_startup_drops_a_closed_guest_index_and_frees_the_slot(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        provider = mock.Mock(spec=["settlement"], settlement=settle)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=provider)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            self.assertIsInstance(consume_guest_permission(fixture, guest, holder)[0], wire.FirstAuthorization)
            guest_key = execution_identity.attempt_key(guest.episode, guest.attempt)
            state = admission_state.read_state(fixture.state_dir)
            closed = replace(state.assignments[guest_key], state=placement.ClosedAssignment("completed"),
                terminal_report=placement.TerminalAttemptReport(placement.AttemptCompleted(0),
                    placement.DispatchPathSettled(), fixture.clock.now()))
            state.assignments[guest_key] = closed
            path = fixture.state_dir / "state.json"
            _ = path.write_text(wire.encode_record(state))

            fixture.restart()
            other = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, other)
            self.assertEqual(assignment_for(fixture, other).destination, guest.destination)
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            restored = wire.parse_record(path.read_text(), admission_state.ServiceState)
            self.assertNotIn(guest.episode, restored.current_assignments)
            self.assertEqual(restored.assignments[guest_key], closed)
            self.assertTrue(all(guest_key not in worker.dispatch_probes
                                for worker in fixture.server.host_targets.values()))
            settle.assert_not_called()

    def test_scaler_availability_uses_the_requested_gate_mode(self) -> None:
        for mode, flag in ((SuiteMode.TARGETED, "--affected"), (SuiteMode.GATE, "--tests-only")):
            with self.subTest(mode=mode), PlacementFixture() as fixture:
                fixture.configure_cloud_lanes(1)
                request = scaler_gate_request(fixture)
                candidate = request.constraints.candidates[0]
                peak = request.profile.peak.bytes
                profile = records.ProgramProfile(mode.value, request.profile.repo, request.profile.worktree,
                    records.HistoryPeakSizing(peak, records.FirstProgramPeak(peak), fixture.clock.now()))
                request = replace(request, profile=profile, constraints=replace(request.constraints,
                    command=("gate.py", flag), candidates=(candidate,)))
                availability = mock.Mock(return_value=placement.Available())
                provider = mock.Mock(spec=service.CloudGateProvider, availability=availability)
                fixture.server.host_probe = fixture.read_host_evidence
                with (mock.patch.object(service, "scaler_provider", return_value=provider),
                      mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                    self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                    worker = fixture.server.host_targets[("scaler", candidate.destination.target)]
                    assert isinstance(worker, ManualEvidenceWorker)
                    _ = worker.probe_next()
                    availability.assert_called_once_with(mode=mode, daily_limit=COUNTED_IN_DAILY_LIMIT, pin=NO_PIN)
                    _ = fixture.run_pass()
                    self.assertEqual(assignment_for(fixture, request).destination, candidate.destination)

    def test_scaler_keys_share_one_availability_reading_in_each_waiting_pass(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure_cloud_lanes(1)
            fixture.configure(waiting_pass_seconds=1)
            request = scaler_gate_request(fixture)
            first = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
            second = replace(first, command=(*first.command, "--module", "lib/test_conf.py"))
            targeted = replace(first, step=SuiteMode.TARGETED.value)
            availability = mock.Mock(return_value=placement.Available())
            provider = mock.Mock(spec=service.CloudGateProvider, availability=availability)
            with mock.patch.object(service, "scaler_provider", return_value=provider):
                started = fixture.clock.now()
                evidence = [fixture.read_host_evidence(key) for key in (first, second)]
                self.assertEqual(availability.call_args_list, [mock.call(mode=SuiteMode.GATE, daily_limit=COUNTED_IN_DAILY_LIMIT, pin=NO_PIN)])
                for item in evidence:
                    assert isinstance(item, placement.FreshHostEvidence), item
                    self.assertEqual((item.observed_at, item.eligibility), (started, placement.AllowedHost()))
                with self.subTest(mode=SuiteMode.TARGETED):
                    _ = fixture.read_host_evidence(targeted)
                    self.assertEqual(availability.call_args_list[-1], mock.call(mode=SuiteMode.TARGETED, daily_limit=COUNTED_IN_DAILY_LIMIT, pin=NO_PIN))
                availability.reset_mock()
                fixture.clock.advance(0.5)
                _ = fixture.read_host_evidence(second)
                availability.assert_not_called()
                fixture.clock.advance(0.5)
                renewed = fixture.read_host_evidence(second)
                availability.assert_called_once_with(mode=SuiteMode.GATE, daily_limit=COUNTED_IN_DAILY_LIMIT, pin=NO_PIN)
                assert isinstance(renewed, placement.FreshHostEvidence), renewed
                self.assertEqual(renewed.observed_at, fixture.clock.now())
                with self.subTest(pin="--box-type"):
                    # List 931: a pinned run reads only its own rows, so it never shares the reading of an unpinned run.
                    availability.reset_mock()
                    _ = fixture.read_host_evidence(replace(first, aws_only=gate_pin("c7a.8xlarge", "")))
                    availability.assert_called_once_with(mode=SuiteMode.GATE, daily_limit=COUNTED_IN_DAILY_LIMIT,
                                                         pin=gate_pin("c7a.8xlarge", ""))

    def test_a_run_with_a_current_scaler_assignment_shows_only_in_running(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = scaler_gate_request(fixture)
            cloud, _guest, local = request.constraints.candidates
            request = replace(request, constraints=replace(request.constraints, candidates=(cloud, local)))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, _folder = scaler_launch(fixture, request, assignment)
            authorization, = fixture.server.handle_request(consume_permission("launch", assignment, binding.claim))
            assert isinstance(authorization, wire.FirstAuthorization), authorization
            _ = fixture.run_pass()
            saved = fixture.server.assignments[fixture.server.current_assignments[request.episode]]
            # The natedev fallback place stays in the queue while AWS starts the run.
            self.assertIsInstance(saved.remote_start_hold, records.RemoteStartHold)
            self.assertIn(request.episode, fixture.server.waiters)
            reply, = fixture.server.handle_request(wire.ViewRequest())
            decoded = wire.parse_reply(wire.encode_reply(reply))
            assert isinstance(decoded, wire.ViewReply), decoded
            self.assertEqual(decoded.reading.view.waiting, ())
            self.assertEqual(list(decoded.reading.ordered), [])
            self.assertIn(cloud.destination.host, [step.assignment_host for step in decoded.reading.view.running])

    def test_an_aws_box_log_ends_the_natedev_fallback_place(self) -> None:
        # List 1027: an AWS run keeps no memory place on natedev once its box proves the start.
        with PlacementFixture(private_child_starts=True) as fixture:
            request = scaler_gate_request(fixture)
            cloud, _guest, local = request.constraints.candidates
            request = replace(request, constraints=replace(request.constraints, candidates=(cloud, local)))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, _folder = scaler_launch(fixture, request, assignment)
            authorization, = fixture.server.handle_request(consume_permission("launch", assignment, binding.claim))
            assert isinstance(authorization, wire.FirstAuthorization), authorization
            _ = fixture.run_pass()
            assignment_id = fixture.server.current_assignments[request.episode]
            permission = fixture.server.assignments[assignment_id].permission
            assert isinstance(permission, placement.PermissionConsumed), permission
            assert isinstance(request.local, wire.LocalAdmissionContext)
            sidecar = Path(request.local.sidecar)
            kept: tuple[tuple[cloud_progress.CloudState, float], ...] = (
                ("requesting", permission.consumed_at + 1), ("running", permission.consumed_at - 1))
            for state, updated_at in kept:
                with self.subTest(kept=state, updated_at=updated_at):
                    cloud_progress.publish(sidecar, cloud_progress.CloudProgress(state, 32, 0, updated_at))
                    _ = fixture.run_pass()
                    saved = fixture.server.assignments[assignment_id]
                    self.assertIsInstance(saved.remote_start_hold, records.RemoteStartHold)
                    self.assertIn(request.episode, fixture.server.waiters)
            cloud_progress.publish(sidecar, cloud_progress.CloudProgress("running", 32, 0, permission.consumed_at + 1))
            _ = fixture.run_pass()
            saved = fixture.server.assignments[assignment_id]
            self.assertIsInstance(saved.remote_start_hold, records.RemoteStartHoldEnded)
            self.assertNotIn(request.episode, fixture.server.waiters)

    def test_the_aws_limit_counts_a_run_on_a_scaler_target(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            fixture.configure_cloud_lanes(16)
            request = scaler_gate_request(fixture)
            cloud, _guest, local = request.constraints.candidates
            request = replace(request, constraints=replace(request.constraints, candidates=(cloud, local)))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, _folder = scaler_launch(fixture, request, assignment)
            authorization, = fixture.server.handle_request(consume_permission("launch", assignment, binding.claim))
            assert isinstance(authorization, wire.FirstAuthorization), authorization
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            decoded = wire.parse_reply(wire.encode_reply(reply))
            assert isinstance(decoded, wire.ViewReply), decoded
            reading = decoded.reading
            # The run has no cloud row, but it holds one of the 16 slots.
            assert isinstance(reading, wire.CloudQueueRead), reading
            self.assertEqual((reading.cloud, reading.cloud_slots, reading.cloud_slots_used), ((), 16, 1))

    def test_scaler_reconciles_only_pending_expired_bookings_on_the_worker(self) -> None:
        self.check_worker_reconcile(guest=False)

    def test_mac_linux_reconciles_only_pending_held_attempts_on_the_worker(self) -> None:
        self.check_worker_reconcile(guest=True)

    def test_guest_reconcile_checks_slot_after_resolving_method(self) -> None:
        reconcile = mock.Mock()
        slot_released = threading.Event()

        class Provider:
            settlement: mock.Mock = mock.Mock(return_value=placement.Pending("guest end unknown"))

            @property
            def reconcile_unproven(self) -> mock.Mock:
                slot_released.set()
                return reconcile

        with mock.patch.object(service, "mac_linux_provider", return_value=Provider()):
            result = service.guest_settlement("episode", 1, legacy_holder_ended=False,
                holds_slot=lambda: not slot_released.is_set())
        self.assertIsInstance(result, placement.DispatchPathPending)
        self.assertTrue(slot_released.is_set())
        reconcile.assert_not_called()

    def check_worker_reconcile(self, *, guest: bool) -> None:
        class SingleReadWorker(service.HostEvidenceWorker):
            @override
            def _read(self) -> None:
                LauncherHangGuard("Request settlement evidence").event(self.requested)
                with self.lock:
                    if self.stopped.is_set():
                        return
                    subscription = self.subscriptions[self.key]
                _ = self._probe(self.key, subscription)
                reading.set()

        pending = placement.Pending("launch unknown")
        cases = [(pending, True, False, True, 1),
                 (placement.Settled(), True, False, True, 0),
                 (pending, False, False, True, 0),
                 (pending, True, True, True, int(guest))]
        if not guest:
            cases.append((pending, True, False, False, 1))
        for result, supports_reconcile, report_during_read, expired, expected_calls in cases:
            with (self.subTest(result=result, supports_reconcile=supports_reconcile,
                               report_during_read=report_during_read, expired=expired),
                  PlacementFixture(private_child_starts=True) as fixture):
                request = mac_linux_and_natedev_request(fixture) if guest else scaler_gate_request(fixture)
                key = publish_candidate(fixture, request).key
                assignment = assignment_for(fixture, request)
                scaler: tuple[gate_dispatch.GateDispatchBinding, Path] | None = None
                if guest:
                    authorization, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
                else:
                    scaler = scaler_launch(fixture, request, assignment)
                    if not expired:
                        binding, _folder = scaler
                        with aws_ledger.CostLedger(binding.directory).transaction() as state:
                            booked, = state.gate_reservations
                            cleanup = aws_ledger.GateCleanupPending(
                                aws_ledger.GateCleanupTargets("us-east-2", ("i-fixture",)))
                            state.gate_reservations[:] = [replace(booked, expires=int(fixture.clock.now()) + 60,
                                                                 cleanup=cleanup)]
                    consume = consume_permission("launch", assignment, scaler[0].claim)
                    authorization, = fixture.server.handle_request(consume)
                assert isinstance(authorization, wire.FirstAuthorization), authorization
                reading, released = threading.Event(), threading.Event()
                guard = LauncherHangGuard("Read settlement evidence")
                reconcile_threads: list[threading.Thread] = []

                def record_reconcile(*_arguments: object) -> None:
                    reconcile_threads.append(threading.current_thread())

                def reconcile_scaler(binding: gate_dispatch.GateDispatchBinding) -> None:
                    record_reconcile(binding)
                    cloud_gate_run.reconcile_dispatch(binding)

                def read_settlement(_episode: str, _attempt: int, *,
                                    legacy_holder_ended: bool = False) -> placement.Pending | placement.Settled:
                    self.assertFalse(legacy_holder_ended)
                    if report_during_read:
                        reading.set()
                        guard.event(released)
                    return result

                settle_journal = gate_dispatch.GateDispatchJournal.settle
                journal_reads: list[tuple[Path, gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending]] = []

                def settle_scaler(journal: gate_dispatch.GateDispatchJournal, claim: placement.ProviderClaimReference,
                                  holder: placement.ClaimHolderIdentity
                                  ) -> gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending:
                    if scaler is not None and threading.current_thread() is not threading.main_thread():
                        binding, folder = scaler
                        if isinstance(result, placement.Settled):
                            confirm_scaler_absent(binding, folder, fixture.clock.now())
                        observed = settle_journal(journal, claim, holder)
                        journal_reads.append((journal.path, observed))
                        if report_during_read:
                            reading.set()
                            guard.event(released)
                        return observed
                    return settle_journal(journal, claim, holder)

                reconcile = mock.Mock(side_effect=record_reconcile if guest else reconcile_scaler)
                settle = mock.Mock(side_effect=read_settlement)
                reconcile_name = "reconcile_unproven" if guest else "reconcile_dispatch"
                hooks = {reconcile_name: reconcile} if supports_reconcile else {}
                provider = mock.Mock(spec=["settlement", *hooks], settlement=settle, **hooks)
                provider_name = "mac_linux_provider" if guest else "scaler_provider"
                with (mock.patch.object(service, provider_name, return_value=provider),
                      mock.patch.object(gate_dispatch.GateDispatchJournal, "settle", settle_scaler),
                      mock.patch.object(cloud_gate, "time", mock.Mock(wraps=time, time=fixture.clock.now)),
                      mock.patch.object(cloud_gate_run, "time", mock.Mock(wraps=time, time=fixture.clock.now)),
                      mock.patch.object(cloud_gate, "start_reconcile_service") as start_reconcile,
                      mock.patch.object(service, "HostEvidenceWorker", SingleReadWorker)):
                    self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(assignment))[0], wire.Ok)
                    if guest:
                        _ = fixture.run_pass()
                    worker = fixture.server.host_readers[key].worker
                    assert isinstance(worker, SingleReadWorker)
                    if report_during_read:
                        try:
                            guard.event(reading)
                            if scaler is not None:
                                confirm_scaler_absent(*scaler, fixture.clock.now())
                            outcome = placement.AttemptCompleted(0) if guest else placement.AttemptDeclined("ended")
                            report = wire.ExecutionReport("settled", assignment, authorization.claim,
                                execution_identity.ExecutionNotStarted(), outcome,
                                placement.DispatchPathSettled())
                            _ = fixture.server.handle_request(report)
                            self.assertEqual(assignment.episode in fixture.server.current_assignments, guest)
                        finally:
                            released.set()
                    guard.join(worker.thread)
                exact_attempt = (assignment.episode, int(assignment.attempt, 16))
                if guest:
                    settle.assert_called_once_with(*exact_attempt, legacy_holder_ended=False)
                else:
                    assert scaler is not None
                    (journal_path, observation), = journal_reads
                    self.assertEqual(journal_path, scaler[0].journal)
                    if not isinstance(result, placement.Settled):
                        self.assertIsInstance(observation, placement.DispatchPathPending)
                    settle.assert_not_called()
                self.assertEqual(reconcile.call_count, expected_calls)
                if expected_calls:
                    if scaler is None:
                        reconcile.assert_called_once_with(*exact_attempt)
                    else:
                        reconcile.assert_called_once_with(scaler[0])
                    self.assertEqual(reconcile_threads, [worker.thread])
                if scaler is not None and expired and expected_calls:
                    binding, _folder = scaler
                    start_reconcile.assert_called_once_with(
                        cloud_gate.reconcile_command(binding.directory, start_only=True, account=binding.account_settings),
                        cloud_gate.settings().number("api_timeout_s"), existing_unit="cloud-gate-reconcile")
                else:
                    start_reconcile.assert_not_called()

    def test_guest_settlement_refuses_unused_permission(self) -> None:
        for owner_exits in (False, True):
            with self.subTest(owner_exits=owner_exits), PlacementFixture(private_child_starts=True) as fixture:
                request = mac_linux_and_natedev_request(fixture)
                _ = publish_candidate(fixture, request)
                guest = assignment_for(fixture, request)
                probe = wire.SettlementRequest(guest)
                self.assertIsInstance(fixture.server.handle_request(probe)[0], wire.Refused)
                if owner_exits:
                    fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
                    _ = fixture.run_pass()
                    self.assertNotIn(guest.episode, fixture.server.current_assignments)
                else:
                    holder = guest_gate(fixture, guest)
                    self.assertIsInstance(consume_guest_permission(fixture, guest, holder)[0], wire.FirstAuthorization)
                    self.assertIsInstance(fixture.server.handle_request(probe)[0], wire.Ok)

    def test_restart_clears_legacy_settlement_on_unused_guest_permission(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            key = execution_identity.attempt_key(guest.episode, guest.attempt)
            saved = fixture.server.assignments[key]
            legacy = placement.TerminalAttemptReport(admission_state.GUEST_SETTLEMENT_REQUESTED,
                placement.DispatchPathPending("launch settlement is pending"), fixture.clock.now())
            fixture.server.assignments[key] = replace(saved, terminal_report=legacy)
            fixture.server.persist()
            fixture.restart()
            holder = guest_gate(fixture, guest)
            self.assertIsInstance(consume_guest_permission(fixture, guest, holder)[0], wire.FirstAuthorization)

    def test_pending_scaler_settlement_blocks_reassignment_across_restart(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            fixture.configure_cloud_lanes(1)
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, folder = scaler_launch(fixture, request, assignment)
            claim = binding.claim
            consume = consume_permission("launch", assignment, claim)
            self.assertIsInstance(fixture.server.handle_request(consume)[0], wire.FirstAuthorization)
            reconcile = mock.Mock()
            provider = mock.Mock(spec=service.CloudGateProvider, reconcile_dispatch=reconcile)
            pending_read, settled_read = threading.Event(), threading.Event()
            attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            run_probe = cast(Callable[[service.HostEvidenceWorker, placement.HostEvidenceKey, object], bool],
                             getattr(service.HostEvidenceWorker, "_probe"))

            def observe(worker: service.HostEvidenceWorker, key: placement.HostEvidenceKey, subscription: object) -> bool:
                # The loop can read the dispatch before the patch; count only this probe's reading (L2832).
                # A probe that started before the restart reports to the event of its own server.
                started, own_pending_read = time.monotonic(), pending_read
                keep_running = run_probe(worker, key, subscription)
                with worker.lock:
                    observed = worker.dispatch_observations.get(attempt)
                    if keep_running and observed is not None and observed.observed_monotonic >= started:
                        if isinstance(observed.result, placement.DispatchPathSettled):
                            settled_read.set()
                        else:
                            own_pending_read.set()
                return keep_running

            with (mock.patch.object(service, "scaler_provider", return_value=provider),
                  mock.patch.object(service.HostEvidenceWorker, "_probe", observe)):
                probe = wire.SettlementRequest(assignment)
                payload = wire.encode_request(probe)
                self.assertNotIn('"request_id"', payload)
                self.assertNotIn('"code_version"', payload)
                self.assertEqual(wire.parse_request(payload), probe)
                self.assertIsInstance(fixture.server.handle_request(probe)[0], wire.Ok)
                self.assertTrue(pending_read.wait(TEST_HANG_GUARD_SECS))
                reconcile.assert_called_with(binding)
                fixture.restart()
                reconcile.reset_mock()
                pending_read = threading.Event()
                key = publish_candidate(fixture, request).key
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                self.assertEqual(fixture.server.current_assignments.get(request.episode), attempt)
                reader = fixture.server.host_readers[key].worker
                reader.expedite(key)
                self.assertTrue(pending_read.wait(TEST_HANG_GUARD_SECS))
                reconcile.assert_called_with(binding)
                confirm_scaler_absent(binding, folder, fixture.clock.now())
                reader.expedite(key)
                self.assertTrue(settled_read.wait(TEST_HANG_GUARD_SECS))
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, request)
                _ = fixture.run_pass()
                replacement = assignment_for(fixture, request)
                self.assertEqual((replacement.episode, replacement.since), (assignment.episode, assignment.since))
                self.assertNotEqual(replacement.attempt, assignment.attempt)
                with reader.lock:
                    self.assertNotIn(attempt, reader.dispatch_probes)

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_mac_busy_refusal_requires_a_new_free_reading(self) -> None:
        for report_kind in ("claim failure", "execution report"):
            with self.subTest(report=report_kind), PlacementFixture() as fixture:
                request = placement_request(fixture)
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                cached = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                peer = placement_request(fixture, session=OwningSession("peer-session"), scope=RepositoryScope("peer"))
                _ = publish_candidate(fixture, peer)
                if report_kind == "claim failure":
                    fixture.clock.advance(1)
                report = (wire.ClaimFailure("mac-busy", assignment, "busy") if report_kind == "claim failure"
                          else wire.ExecutionReport("mac-busy", assignment, placement.assigned_claim_reference(assignment),
                              execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("busy"),
                              placement.DispatchPathSettled()))
                refused, = fixture.server.handle_request(report)
                assert isinstance(refused, wire.DispatchStatus), refused
                self.assertEqual(refused.state, placement.ClosedAssignment("busy"))
                self.assertIsInstance(refused.permission, placement.PermissionAvailable)
                reader = fixture.server.host_readers[cached.key]
                with reader.worker.lock:
                    self.assertEqual(reader.worker.due[cached.key], float("-inf"))

                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))
                self.assertIsInstance(fixture.server.handle_request(peer)[0], wire.PlacementWait)

                _ = publish_candidate(fixture, request)
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, request, placement.TemporaryExclusion("busy"))
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, request)
                replacement = assignment_for(fixture, request)
                self.assertNotEqual(replacement.attempt, assignment.attempt)
                self.assertEqual(replacement.since, assignment.since)
                self.assertEqual(assignment_for(fixture, request), replacement)

    def test_unstarted_attempt_with_a_kept_claim_moves_to_another_machine(self) -> None:
        for authorized in (False, True):
            with self.subTest(authorized=authorized), PlacementFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, constraints=replace(request.constraints,
                    candidates=(*request.constraints.candidates, local_candidate(fixture))))
                if authorized:
                    assignment = authorize_mac(fixture, request).assignment
                else:
                    _ = publish_candidate(fixture, request)
                    assignment = assignment_for(fixture, request)
                self.assertEqual(assignment.destination.provider, "mac")
                claim = adopt_assignment(fixture, request, assignment)
                closed, = fixture.server.handle_request(wire.ExecutionReport("lost-link", assignment, claim,
                    execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("unreachable"),
                    placement.DispatchPathSettled()))
                assert isinstance(closed, wire.DispatchStatus), closed
                self.assertEqual(closed.state, placement.ClosedAssignment("unreachable"))

                granted, = fixture.server.handle_request(request)
                assert isinstance(granted, wire.LocalPlacementGranted), granted
                replacement = granted.assignment
                self.assertEqual(replacement.destination.provider, "local")
                self.assertEqual((replacement.episode, replacement.since), (assignment.episode, assignment.since))
                self.assertNotEqual(replacement.attempt, assignment.attempt)

                # The live holder of the kept claim holds the Mac for every other step.
                evidence = fixture.provider_evidence[fixture.server.host_evidence_key(request, assignment.destination)]
                assert isinstance(evidence, placement.FreshHostEvidence), evidence
                self.assertEqual([held.reference for held in evidence.claims], [claim])
                peer = placement_request(fixture, session=OwningSession("peer-session"))
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, peer, claims=evidence.claims)
                waiting, = fixture.server.handle_request(peer)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, peer)
                self.assertEqual(assignment_for(fixture, peer).destination, assignment.destination)

    def test_a_mac_only_step_takes_over_the_claim_of_its_lost_link(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            reference = adopt_assignment(fixture, request, assignment)
            runner = fixture.proc.spawn()
            holder = placement.ClaimHolderIdentity(fixture.server.host, runner.pid, runner.start_time)
            kept = placement.AdoptedProviderClaim(reference, holder, assignment.session, assignment.destination.host, "")
            _ = fixture.server.handle_request(wire.ExecutionReport("lost-link", assignment, reference,
                execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("unreachable"),
                placement.DispatchPathSettled()))
            config = fixture.server.last_usable_configuration
            assert isinstance(config, records.MemoryConfig)
            fixture.clock.advance(config.remote_decline_wait_seconds)

            _ = publish_candidate(fixture, request, claims=(kept,))
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))

            # The claim stays. Its runner ended, so the same step can clean the Mac.
            fixture.proc.kill(runner)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request, claims=(kept,))
            replacement = assignment_for(fixture, request)
            self.assertEqual(replacement.destination, assignment.destination)
            self.assertNotEqual(replacement.attempt, assignment.attempt)

    def assert_mac_busy_report_requires_fresh_evidence(self, outcome: placement.PrelaunchRefused | placement.AttemptDeclined,
                                                       path: placement.DispatchPathState) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            request = placement_request(fixture)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            cached = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            claim = placement.assigned_claim_reference(assignment)
            if isinstance(outcome, placement.AttemptDeclined):
                claim = adopt_assignment(fixture, request, assignment)
                self.assertEqual(fixture.server.handle_request(consume_permission("launch", assignment, claim)),
                                 [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])

            peer = placement_request(fixture, session=OwningSession("peer-session"), scope=RepositoryScope("peer"))
            self.assertIsInstance(fixture.server.handle_request(peer)[0], wire.PlacementWait)
            peer_cached = publish_candidate(fixture, peer)
            worker = fixture.server.host_readers[cached.key].worker
            with worker.lock:
                generation = worker.refresh_generation
            fixture.clock.advance(1)
            report = wire.ExecutionReport("mac-busy", assignment, claim, execution_identity.ExecutionNotStarted(),
                                          outcome, path)
            status, = fixture.server.handle_request(report)
            assert isinstance(status, wire.DispatchStatus), status
            self.assertEqual(status.state, placement.CurrentAssignment())
            with worker.lock:
                refresh_generation = worker.refresh_generation
                peer_due = worker.due[peer_cached.key]

            waiting, = fixture.server.handle_request(peer)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))
            self.assertEqual(refresh_generation, generation + 1)
            self.assertEqual(peer_due, float("-inf"))

            _ = publish_candidate(fixture, peer)
            self.assertIsInstance(fixture.server.handle_request(peer)[0], wire.PlacementWait)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, peer, placement.TemporaryExclusion("busy"))
            self.assertIsInstance(fixture.server.handle_request(peer)[0], wire.PlacementWait)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, peer)
            self.assertEqual(assignment_for(fixture, peer).destination, peer_cached.key.destination)

    def test_pending_mac_busy_refusal_requires_a_new_free_reading_for_other_waiters(self) -> None:
        self.assert_mac_busy_report_requires_fresh_evidence(placement.PrelaunchRefused("busy"),
            placement.DispatchPathPending("claim settlement is pending"))

    def test_mac_busy_decline_after_authorization_requires_a_new_free_reading_for_other_waiters(self) -> None:
        for path in (placement.DispatchPathPending("claim settlement is pending"), placement.DispatchPathSettled()):
            with self.subTest(path=path):
                self.assert_mac_busy_report_requires_fresh_evidence(placement.AttemptDeclined("busy"), path)

    def test_scaler_declines_wait_for_a_new_available_reading(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = scaler_gate_request(fixture)
            request = replace(request, constraints=replace(request.constraints, candidates=request.constraints.candidates[:1]))
            provider = mock.Mock(spec=service.CloudGateProvider, settlement=mock.Mock(return_value=placement.Settled()))
            with (mock.patch.object(service, "scaler_provider", return_value=provider),
                  mock.patch.object(service.HostEvidenceWorker, "dispatch_pending",
                                    autospec=True, side_effect=dispatch_probe_pending)):
                attempts: set[str] = set()
                for decline in range(3):
                    _ = publish_candidate(fixture, request)
                    assignment = assignment_for(fixture, request)
                    attempts.add(assignment.attempt)
                    _ = fixture.server.handle_request(wire.ClaimFailure(f"decline-{decline}", assignment, "no capacity"))
                    self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                    # After the decline wait ends, AWS still needs a new available reading.
                    fixture.clock.advance(181)
                    _ = publish_candidate(fixture, request, placement.TemporaryExclusion("no quota"))
                    self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                    fixture.clock.advance(1)
                _ = publish_candidate(fixture, request)
                replacement = assignment_for(fixture, request)
                self.assertEqual(replacement.destination, request.constraints.candidates[0].destination)
                self.assertNotIn(replacement.attempt, attempts)

    def test_gate_retry_requests_each_persist_once(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            binding, folder = scaler_launch(fixture, request, assignment)
            self.assertIsInstance(fixture.server.handle_request(consume_permission(
                "launch", assignment, binding.claim))[0], wire.FirstAuthorization)
            server = fixture.server
            peer = fixture.proc.spawn(used=0)
            outbound, inbound = socket.socketpair()

            def record_version(_request: wire.Request, _connection: service.Connection, *,
                               persist_change: bool = True) -> None:
                server.caller_versions[records.run_owner(peer.pid, peer.start_time)] = "fixture-version"
                if persist_change:
                    server.persist()

            with (outbound, inbound, mock.patch.object(server, "_record_caller_version", side_effect=record_version),
                  mock.patch.object(server, "_pass_gap_open", return_value=True),
                  mock.patch.object(server, "persist", wraps=server.persist) as persist):
                failure = wire.ClaimFailure("decline", assignment, "no capacity", code_version="fixture-version")
                connection = service.Connection(outbound)
                result, = server.handle_request(failure, connection)
                assert isinstance(result, wire.DispatchStatus), result
                self.assertIsInstance(result.retry, placement.RetryAt)
                persist.assert_called_once()
                persist.reset_mock()
                with mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=True):
                    self.assertIsInstance(server.handle_request(request, connection)[0], wire.PlacementWait)
                persist.assert_called_once()
                persist.reset_mock()
                confirm_scaler_absent(binding, folder, fixture.clock.now())
                fixture.clock.advance(181)
                _ = publish_candidate(fixture, request)
                with mock.patch.object(service.HostEvidenceWorker, "dispatch_pending", return_value=False):
                    self.assertIsInstance(server.handle_request(request, connection)[0], wire.Assignment)
                persist.assert_called_once()
                persist.reset_mock()
                cancel = wire.CancelPlacement("cancel", request.episode, request.owner, "ended", code_version="fixture-version")
                self.assertIsInstance(server.handle_request(cancel, connection)[0], wire.Ok)
                persist.assert_called_once()

    def test_scaler_execution_report_persists_one_transition(self) -> None:
        # Let the report handler settle the journal without a concurrent probe.
        with mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            self.check_execution_report_persist_count(guest=False)

    def test_mac_linux_execution_report_persists_one_transition(self) -> None:
        self.check_execution_report_persist_count(guest=True)

    def check_execution_report_persist_count(self, *, guest: bool) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = mac_linux_and_natedev_request(fixture) if guest else scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            scaler: tuple[gate_dispatch.GateDispatchBinding, Path] | None = None
            if guest:
                authorization, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
            else:
                scaler = scaler_launch(fixture, request, assignment)
                consume = consume_permission("launch", assignment, scaler[0].claim)
                authorization, = fixture.server.handle_request(consume)
            assert isinstance(authorization, wire.FirstAuthorization), authorization
            outbound, inbound = socket.socketpair()
            with outbound, inbound:
                server = fixture.server

                def record_version(_request: wire.Request, _connection: service.Connection, *,
                                   persist_change: bool = True) -> None:
                    if persist_change:
                        server.persist()

                outcome = placement.AttemptCompleted(0) if guest else placement.AttemptDeclined("ended")
                for path in (placement.DispatchPathPending("pending"), placement.DispatchPathSettled()):
                    if scaler is not None and isinstance(path, placement.DispatchPathSettled):
                        confirm_scaler_absent(*scaler, fixture.clock.now())
                    report = wire.ExecutionReport("execution", assignment, authorization.claim,
                        execution_identity.ExecutionNotStarted(), outcome, path, code_version="fixture-version")
                    with (mock.patch.object(server, "_record_caller_version", side_effect=record_version),
                          mock.patch.object(server, "persist", wraps=server.persist) as persist):
                        self.assertIsInstance(server.handle_request(report, service.Connection(outbound))[0],
                                              wire.DispatchStatus)
                        persist.assert_called_once()
                self.assertEqual(assignment.episode in server.current_assignments, guest)

    def test_gate_keeps_backups_waiting_when_aws_has_no_quota(self) -> None:
        for mode in ("allowed", "fixed exclusion", "Mac block"):
            with self.subTest(mode=mode), PlacementFixture() as fixture:
                request = scaler_gate_request(fixture)
                cloud, guest, local = request.constraints.candidates
                if mode == "fixed exclusion":
                    guest = replace(guest, eligibility=placement.FixedExclusion("repo"))
                request = replace(request, constraints=replace(request.constraints, candidates=(cloud, guest, local)))
                no_quota = placement.TemporaryExclusion("no quota")
                provider = mock.Mock(spec=service.CloudGateProvider,
                    availability=mock.Mock(return_value=placement.Unavailable(no_quota.reason)))
                with mock.patch.object(service, "scaler_provider", return_value=provider):
                    key = fixture.server.host_evidence_key(request, cloud.destination)
                    fixture.server.host_requests[key] = request
                    evidence = fixture.server.read_provider_evidence(key)
                assert isinstance(evidence, placement.FreshHostEvidence), evidence
                self.assertEqual(evidence.eligibility, no_quota)
                fixture.server.publish_host_evidence(evidence)
                guest_request = replace(request, constraints=replace(request.constraints, candidates=(guest,)))
                guest_state = placement.TemporaryExclusion("blocked") if mode == "Mac block" else placement.AllowedHost()
                if mode == "Mac block":
                    guest_key = fixture.server.host_evidence_key(request, guest.destination)
                    fixture.server.host_requests[guest_key] = request
                    block = mock.Mock(spec=mac_test.ActiveMacBlock)
                    with mock.patch.object(mac_test, "blocking_claim_block", return_value=block):
                        observed = fixture.server.read_provider_evidence(guest_key)
                    assert isinstance(observed, placement.FreshHostEvidence), observed
                    self.assertEqual(observed.eligibility, guest_state)
                _ = publish_candidate(fixture, guest_request, guest_state)
                local_key = fixture.server.host_evidence_key(request, local.destination)
                fixture.provider_evidence[local_key] = placement.FreshHostEvidence(local_key,
                    fixture.clock.now(), "", placement.TemporaryExclusion("blocked"))
                other_caller = replace(request, owner=placement_request(fixture).owner)
                other_key = fixture.server.host_evidence_key(other_caller, local.destination)
                self.assertNotEqual(other_key, local_key)
                other_host = fixture.read_provider(other_key)
                assert isinstance(other_host, placement.FreshHostEvidence)
                self.assertEqual(other_host.eligibility, placement.AllowedHost())
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.PlacementWait), reply
                aws_first = placement.TemporaryExclusion(AWS_FIRST_REASON)
                self.assertEqual(tuple(item.eligibility for item in reply.eligibility),
                    (no_quota, guest.eligibility if mode == "fixed exclusion" else aws_first, aws_first))

    def test_aws_skip_for_slots_taken_in_the_same_pass_names_the_full_slots(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure_cloud_lanes(1)
            first = scaler_gate_request(fixture)
            second = scaler_gate_request(fixture)
            for request in (first, second):
                reply, = fixture.server.handle_request(request)
                self.assertIsInstance(reply, wire.PlacementWait)
            # Both steps read free slots; the first grant of the pass takes the last slot.
            for request in (first, second):
                _ = publish_candidate(fixture, request)
            _ = fixture.run_pass()
            key = fixture.server.current_assignments[first.episode]
            self.assertEqual(fixture.server.assignments[key].assignment.destination.provider, "scaler")
            self.assertNotIn(second.episode, fixture.server.current_assignments)
            aws = fixture.server.placement_eligibility[second.episode][0]
            self.assertEqual(aws.destination.provider, "scaler")
            self.assertEqual(aws.eligibility, placement.TemporaryExclusion("cloud slots full"))

    def test_scaler_assignment_consumes_once_and_retains_pending_launch(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure_cloud_lanes(1)
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            self.assertEqual(assignment.destination.provider, "scaler")
            binding, folder = scaler_launch(fixture, request, assignment)
            claim = binding.claim
            saved = fixture.server.assignments[execution_identity.attempt_key(assignment.episode, assignment.attempt)]
            self.assertEqual(saved.provider, claim)
            consume = consume_permission("launch", assignment, claim)
            self.assertIsInstance(fixture.server.handle_request(consume)[0], wire.FirstAuthorization)
            self.assertIsInstance(fixture.server.handle_request(consume)[0], wire.DispatchStatus)
            pending = placement.DispatchPathPending("launch unknown")
            report = wire.ExecutionReport("launch-unknown", assignment, claim, execution_identity.ExecutionNotStarted(),
                placement.AttemptDeclined("launch unknown"), pending)
            with mock.patch.object(service.HostEvidenceWorker, "dispatch_pending",
                                   autospec=True, side_effect=dispatch_probe_pending):
                _ = fixture.server.handle_request(report)
                reply, = fixture.server.handle_request(request)
                self.assertIsInstance(reply, wire.PlacementWait)
                self.assertIn(request.episode, fixture.server.current_assignments)
                other = placement_request(fixture)
                other = replace(other, constraints=replace(request.constraints,
                    candidates=request.constraints.candidates[:1]))
                _ = publish_candidate(fixture, other)
                waiting, = fixture.server.handle_request(other)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion("cloud slots full"))
                legacy = replace(fixture.request(), place=wire.CloudPlace(assignment.destination.target))
                legacy_wait, = fixture.server.handle_request(legacy)
                assert isinstance(legacy_wait, wire.Wait), legacy_wait
                self.assertIsInstance(legacy_wait.reason, wire.CloudSlotWait)
                self.assertNotIn(legacy.episode, fixture.server.reservations)
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                self.assertIsInstance(journal.settle(claim, coordinator_holder(assignment)), placement.DispatchPathPending)
                confirm_scaler_absent(binding, folder, fixture.clock.now())
                _ = fixture.run_pass()
                self.assertNotEqual(fixture.server.current_assignments.get(request.episode),
                    execution_identity.attempt_key(assignment.episode, assignment.attempt))

    def test_gate_restart_preserves_episode_and_queue_place(self) -> None:
        with PlacementFixture() as fixture:
            request = scaler_gate_request(fixture)
            _ = publish_candidate(fixture, request)
            original = assignment_for(fixture, request)
            self.assertEqual(original.destination.provider, "scaler")
            claim = placement.assigned_claim_reference(original)
            _ = fixture.server.handle_request(wire.ExecutionReport("settled-refusal", original, claim,
                execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("no capacity"),
                placement.DispatchPathSettled()))
            self.assertNotIn(request.episode, fixture.server.current_assignments)
            original_place = next(place for place in fixture.server.places.values() if place.episode == request.episode)
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion("no quota"))
            guest_only = replace(request, constraints=replace(request.constraints, candidates=request.constraints.candidates[1:2]))
            _ = publish_candidate(fixture, guest_only)
            local_only = replace(request, constraints=replace(request.constraints, candidates=request.constraints.candidates[2:]))
            _ = publish_candidate(fixture, local_only, placement.TemporaryExclusion("blocked"))
            fixture.restart()
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion("no quota"))
            _ = publish_candidate(fixture, guest_only)
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual((waiting.episode, waiting.since), (original.episode, original.since))
            self.assertIn(placement.CandidateEligibility(guest_only.constraints.candidates[0].destination,
                placement.TemporaryExclusion(AWS_FIRST_REASON)), waiting.eligibility)
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
            _ = publish_candidate(fixture, guest_only)
            replacement = assignment_for(fixture, request)
            self.assertEqual(replacement.destination.target, "mac-linux")
            self.assertEqual((replacement.episode, replacement.since), (original.episode, original.since))
            self.assertNotEqual(replacement.attempt, original.attempt)
            resumed_place = next(place for place in fixture.server.places.values() if place.episode == request.episode)
            self.assertEqual(resumed_place.queue_identity, original_place.queue_identity)

    def test_local_gate_decline_returns_its_reservation_for_a_retry(self) -> None:
        with PlacementFixture() as fixture:
            request = scaler_gate_request(fixture)
            local = request.constraints.candidates[-1]
            request = replace(request, constraints=replace(request.constraints, candidates=(local,)))
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.LocalPlacementGranted), reply
            status, = fixture.server.handle_request(wire.ClaimFailure("no-launch", reply.assignment, "busy"))
            assert isinstance(status, wire.DispatchStatus), status
            self.assertEqual(status.state, placement.ClosedAssignment("busy"))
            self.assertIsInstance(status.retry, placement.RetryAt)
            self.assertNotIn(request.episode, fixture.server.reservations)

    def test_a_tune_of_the_repository_settings_reaches_no_placement_fixture(self) -> None:
        original = cast(Callable[[str], Path], getattr(memory_test_support, "_template"))
        tunes = {
            "build_targets.conf": {"enabled.mac": ("on", "off")},
            "mac_test.conf": {"probe_timeout_s": ("15", "16"),
                              "linux_only.hana": ("hana_video,hana_clerestory", "hana_video")},
        }
        readings: dict[str, list[dict[str, str]]] = {}
        with TemporaryDirectory() as folder:
            for tune in ("pinned", "tuned"):
                tuned = Path(folder) / tune
                tuned.mkdir()
                for name, keys in tunes.items():
                    values = {key: pair[tune == "tuned"] for key, pair in keys.items()}
                    _ = (tuned / name).write_text("".join(
                        f"{key}={values[key]}\n" if (key := line.partition("=")[0]) in values else line + "\n"
                        for line in original(name).read_text().splitlines()))

                def template(name: str, tuned: Path = tuned) -> Path:
                    return tuned / name if name in tunes else original(name)

                with mock.patch.object(memory_test_support, "_template", template), PlacementFixture() as fixture:
                    settings, _, _ = self.target_settings_fixture(fixture)
                    readings[tune] = [{key: conf.read(file).text(key) for key in keys} for file, keys in (
                        ("build_targets", tunes["build_targets.conf"]), ("mac_test", tunes["mac_test.conf"]),
                        (settings, tunes["mac_test.conf"]))]
        self.assertEqual(readings["tuned"], readings["pinned"])

    def test_a_placement_fixture_refuses_settings_outside_its_root(self) -> None:
        with TemporaryDirectory() as outside, mock.patch.object(conf, "directory", return_value=Path(outside)):
            with self.assertRaisesRegex(AssertionError, "must not read the live settings"):
                with PlacementFixture():
                    pass
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_a_placement_fixture_uses_only_its_own_configuration(self) -> None:
        with TemporaryDirectory() as outside:
            inherited = Path(outside) / "not-a-directory"
            _ = inherited.write_text("fixture")
            inherited_environment = dict.fromkeys(("CONF_DIR", "BUILD_TARGETS_STATE_DIR", "GATE_STATE_DIR"),
                                                  str(inherited))
            with mock.patch.dict(os.environ, inherited_environment), PlacementFixture() as fixture:
                self.assertEqual(conf.directory(), fixture.root)
                self.assertEqual(target_config.build_targets_state_root(), fixture.root / ".local/state/build-targets")
                self.assertEqual(Path(os.environ["GATE_STATE_DIR"]), fixture.root / "gate-state")
            self.assertEqual(list(Path(outside).iterdir()), [inherited])

    def test_gate_constraints_name_the_guest_and_natedev(self) -> None:
        from scripts.build_targets import build_targets
        from scripts.lib import build_folders

        with PlacementFixture() as fixture:
            _ = mac_linux_fixture(fixture, enabled="off")
            with (mock.patch.object(eligibility, "repository_identity", return_value=eligibility.KnownRepository("claude")),
                  mock.patch.object(build_folders, "repo_word", return_value="claude")):
                constraints = build_targets.fixed_placement_constraints(fixture.root, "", "lint",
                    ("scripts/production/gate.py", "--affected"), SUBMITTING_SESSION, "source-a")
            self.assertEqual(constraints.candidates, (mac_linux_candidate(), local_candidate(fixture)))

    def test_native_mac_and_guest_take_their_own_claude_lane(self) -> None:
        for machine, native, guest in (("mac", 1, 0), ("mac-linux", 0, 1)):
            with self.subTest(machine=machine), PlacementFixture() as fixture:
                _ = mac_linux_fixture(fixture)
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                    f"lanes.mac.claude_commands={native}\nlanes.mac-linux.claude_commands={guest}\n")
                request = placement_request(fixture, scope=RepositoryScope(".claude"))
                _ = publish_candidate(fixture, request)
                guest_request = replace(request, constraints=replace(request.constraints, candidates=(mac_linux_candidate(),)))
                _ = publish_candidate(fixture, guest_request)
                request = replace(request, constraints=replace(request.constraints,
                    candidates=(*request.constraints.candidates, mac_linux_candidate())))
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.Assignment), reply
                self.assertEqual(reply.assignment.destination.target, machine)

    def test_mac_linux_candidate_checks_switch_backoff_and_the_latest_good_reading(self) -> None:
        cases = (("off", "mac_linux_off"), ("unregistered", "mac_linux_unregistered"),
                 ("unreadable", "mac_linux_backoff_unreadable"), ("active", "mac_linux_backoff"),
                 ("stale", "mac_linux_reading_required"), ("fresh", ""))
        for case, reason in cases:
            with self.subTest(case=case), PlacementFixture() as fixture:
                backoff = mac_linux_fixture(fixture, enabled="off" if case == "off" else "on",
                                            registered=case != "unregistered")
                now = fixture.clock.now()
                if case in ("unreadable", "active", "stale", "fresh"):
                    deadline = now + 5 if case == "active" else now - 1
                    _ = backoff.write_text("invalid" if case == "unreadable" else str(deadline))
                    failed_at = now if case == "stale" else now - 2
                    os.utime(backoff, (failed_at, failed_at))
                guest = mac_linux_candidate()
                request = placement_request(fixture)
                request = replace(request, constraints=replace(request.constraints, candidates=(guest, local_candidate(fixture))))
                _ = publish_candidate(fixture, request)
                reply, = fixture.server.handle_request(request)
                if not reason:
                    assert isinstance(reply, wire.Assignment), reply
                    self.assertEqual(reply.assignment.destination, guest.destination)
                    continue
                if case == "stale":
                    assert isinstance(reply, wire.PlacementWait), reply
                    self.assertEqual(reply.wait, wire.PlacementEvidenceWait())
                    self.assertEqual(reply.eligibility, (
                        placement.CandidateEligibility(guest.destination, placement.EvidenceNeeded(reason)),
                        placement.CandidateEligibility(local_candidate(fixture).destination, ALLOWED_HOST),
                    ))
                    self.assertNotIn(request.episode, fixture.server.reservations)
                    continue
                assert isinstance(reply, wire.LocalPlacementGranted), reply
                self.assertEqual(reply.assignment.destination, local_candidate(fixture).destination)
                self.assertEqual(fixture.server.placement_eligibility[request.episode][0],
                                 placement.CandidateEligibility(guest.destination, placement.TemporaryExclusion(reason)))
                if case == "off":
                    _ = fixture.run_pass()
                    view, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(view, wire.ViewReply)
                    running, = (row for row in view.reading.view.running if row.pid == request.owner.pid)
                    self.assertEqual(running.placement_candidates, (
                        placement.CandidateEligibility(guest.destination, placement.TemporaryExclusion("the guest is off")),
                        placement.CandidateEligibility(local_candidate(fixture).destination, ALLOWED_HOST)))

    def test_one_allowed_candidate_keeps_the_local_admission_reason(self) -> None:
        with PlacementFixture() as fixture:
            _ = only_admitted(fixture.server.handle_request(fixture.request(need=GIB)))
            fixture.allow_next_start()
            fixture.hold_starts()
            step = placement_request(fixture)
            _ = publish_candidate(fixture, step, placement.TemporaryExclusion("busy"))
            candidates = (local_candidate(fixture), *step.constraints.candidates)
            request = replace(step, constraints=replace(step.constraints, candidates=candidates))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            assert isinstance(reply.wait, wire.Wait), reply.wait
            self.assertIsInstance(reply.eligibility[0].eligibility, placement.AllowedHost)
            self.assertIsNone(placement.all_targets_excluded(reply.eligibility))
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply), view
            row, = view.reading.view.waiting
            cause = row.reason.cause if isinstance(row.reason, records.HeadAdmissionStatus) else row.reason
            self.assertIsInstance(cause, records.MemoryPressure)

    def test_a_placement_wait_row_waits_for_a_machine_choice_not_a_reading(self) -> None:
        with PlacementFixture() as fixture:
            backoff = mac_linux_fixture(fixture)
            parent = fixture.request(run=fixture.run_owner())
            _ = only_admitted(fixture.connect(parent).replies())
            # A speculative copy waits for the guest while its parent holds local memory.
            request = replace(placement_request(fixture), purpose=placement.SpeculativeCopy(parent.episode, fixture.clock.now()))
            request = replace(request, constraints=replace(request.constraints, candidates=(mac_linux_candidate(),)))
            now = fixture.clock.now()
            _ = backoff.write_text(str(now + 1))
            os.utime(backoff, (now, now))
            _ = publish_candidate(fixture, request)
            wait, = fixture.server.handle_request(request)
            assert isinstance(wait, wire.PlacementWait), wait
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            decoded = wire.parse_reply(wire.encode_reply(reply))
            assert isinstance(decoded, wire.ViewReply), decoded
            row, = decoded.reading.view.waiting
            self.assertEqual(row.reason, records.MachineChoiceWait())
            self.assertEqual(records.reason_phrase(row.reason, (row,)), "waits for a machine choice")
            self.assertEqual(memory_feed.wait_why(row.reason), "machine choice")

    def test_a_guest_reading_after_backoff_can_restore_a_waiting_guest(self) -> None:
        configuration = self.enterContext(TemporaryDirectory())
        with mock.patch.dict(os.environ, {"CONF_DIR": configuration}), PlacementFixture() as fixture:
            backoff = mac_linux_fixture(fixture)
            guest = mac_linux_candidate()
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, candidates=(guest,)))
            now = fixture.clock.now()
            _ = backoff.write_text(str(now + 1))
            os.utime(backoff, (now, now))
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(backoff.parents[1])}):
                _ = publish_candidate(fixture, request)
                first, = fixture.server.handle_request(request)
                assert isinstance(first, wire.PlacementWait), first
                self.assertEqual(first.eligibility[0].eligibility, placement.TemporaryExclusion("mac_linux_backoff"))
                recorded = (placement.CandidateEligibility(
                    guest.destination, placement.TemporaryExclusion("the guest is in retry backoff")),)
                snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
                assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
                self.assertEqual(tuple(snapshot.inputs.placement_candidates.values()), (recorded,))
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                decoded = wire.parse_reply(wire.encode_reply(reply))
                assert isinstance(decoded, wire.ViewReply)
                row, = decoded.reading.view.waiting
                self.assertEqual((row.pid, row.since, row.placement_candidates),
                                 (request.owner.pid, request.since, recorded))
                fixture.clock.advance(2)
                _ = fixture.run_pass()
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility,
                                 placement.EvidenceNeeded("mac_linux_reading_required"))
                _ = publish_candidate(fixture, request)
                _ = fixture.run_pass()
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                execution = execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                    guest.destination.host, "host-generation-a", 700001, "guest-start"))
                _ = fixture.server.handle_request(wire.ExecutionReport("guest-before-launch", assignment, claim, execution,
                    placement.PrelaunchRefused("fixture")))
                _ = fixture.run_pass()
                with mock.patch.object(mac_run, "claim_held", return_value=True):
                    granted, = fixture.server.handle_request(consume_permission("guest-launch", assignment, claim))
                self.assertEqual(granted, wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM))
                wrong = replace(assignment, attempt="another-attempt")
                _ = fixture.server.handle_request(wire.ExecutionReport("stale-guest-running", wrong, claim, execution))
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                pending, = (row for row in reply.reading.view.running if row.assignment_target == "mac-linux")
                self.assertEqual((pending.confirmed_guest, pending.mac_placement), (None, ""))

                accepted_at = fixture.clock.now()
                _ = fixture.server.handle_request(wire.ExecutionReport("guest-running", assignment, claim, execution))
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                decoded = wire.parse_reply(wire.encode_reply(reply))
                assert isinstance(decoded, wire.ViewReply)
                running, = (row for row in decoded.reading.view.running if row.assignment_target == "mac-linux")
                self.assertEqual((running.pid, running.execution, running.placement_candidates),
                                 (700001, execution, (placement.CandidateEligibility(guest.destination, ALLOWED_HOST),)))
                self.assertEqual(running.confirmed_guest, records.ConfirmedGuest(assignment.attempt))
                self.assertEqual(running.mac_placement, f"{assignment.episode}/{assignment.attempt}")

                fixture.restart()
                key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                self.assertNotIn(key, fixture.server.execution_evidence)
                start = fixture.server.assignments[key].confirmed_guest_start
                assert isinstance(start, records.ConfirmedGuestStart), start
                self.assertEqual(start.accepted_at, accepted_at)
            self.assertEqual((assignment.destination, assignment.since), (guest.destination, request.since))

    def test_guest_start_report_survives_restart_and_closure(self) -> None:
        configuration = self.enterContext(TemporaryDirectory())
        with (mock.patch.dict(os.environ, {"CONF_DIR": configuration}), PlacementFixture() as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            hold = fixture.server.assignments[key].remote_start_hold
            assert isinstance(hold, records.RemoteStartHold), hold
            holder = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(granted, wire.FirstAuthorization)

            def assignment_row(saved: records.SavedPlacementAssignment) -> dict[str, object]:
                return cast(dict[str, object], json.loads(wire.encode_record(saved)))

            original = fixture.server.assignments[key]
            path = fixture.state_dir / "state.json"
            state = cast(dict[str, object], json.loads(path.read_text()))
            rows = cast(dict[str, dict[str, object]], state["assignments"])
            _ = rows[key].pop("confirmed_guest_start", None)
            _ = path.write_text(json.dumps(state))
            fixture.restart()
            self.assertEqual(fixture.server.assignments[key],
                             replace(original, remote_start_hold=records.RemoteStartHoldEnded()))

            fixture.clock.advance(1)
            started_at = fixture.clock.now()
            execution = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                "mac-linux", "fixture-boot", "fixture-machine", assignment.attempt))
            report = wire.ExecutionReport("guest-started", assignment, granted.claim, execution)
            _ = fixture.server.handle_request(report)
            expected = {"kind": "ConfirmedGuestStart", "accepted_at": started_at}
            place_key, = fixture.server.places
            self.assertTrue(fixture.server.places[place_key].move_id)
            fixture.restart()
            self.assertNotIn(key, fixture.server.execution_evidence)
            with self.subTest(state="saved start"):
                self.assertEqual(assignment_row(fixture.server.assignments[key]).get("confirmed_guest_start"), expected)
            _ = fixture.run_pass()
            self.assertLess(fixture.clock.now(), hold.deadline)
            with self.subTest(state="local hold"):
                self.assertEqual(fixture.server.assignments[key].remote_start_hold, records.RemoteStartHoldEnded())
            with self.subTest(state="placement rank"):
                self.assertEqual(fixture.server.places[place_key].move_id, "")
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            running, = (step for step in view.reading.view.running if step.assignment_target == "mac-linux")
            self.assertEqual(running.confirmed_guest, records.ConfirmedGuest(assignment.attempt))

            fixture.clock.advance(1)
            _ = fixture.server.handle_request(replace(report, request_id="guest-start-repeated"))
            completed, = fixture.server.handle_request(replace(report, request_id="guest-completed",
                evidence=execution_identity.ExecutionEvidenceUnavailable("guest exited", fixture.clock.now()),
                outcome=placement.AttemptCompleted(0), path=placement.DispatchPathSettled()))
            assert isinstance(completed, wire.DispatchStatus)
            self.assertEqual(completed.state, placement.CurrentAssignment())

            journal = mac_linux_end_proof_journal()
            journal.parent.mkdir(parents=True, exist_ok=True)
            proof = {"attempt": key, "claim": granted.claim.claim_id, "result": "proven",
                     "detail": "The guest ended", "written_at": fixture.clock.now()}
            with journal.open("a") as stream:
                _ = stream.write(json.dumps(proof) + "\n")
            _ = fixture.run_pass()
            evidence_key = fixture.server.settlement_host_keys[key]
            worker = fixture.server.host_readers[evidence_key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), evidence_key)
            _ = fixture.run_pass()
            closed = admission_state.read_state(fixture.state_dir).assignments[key]
            self.assertEqual(closed.state, placement.ClosedAssignment("completed"))
            self.assertEqual(assignment_row(closed).get("confirmed_guest_start"), expected)

    def test_guest_route_closes_passed_and_failed_attempts_as_completed(self) -> None:
        for status, checkout_change, expected_status in ((0, "", 0), (17, "", 17),
                                                         (0, "head", 1), (17, "tree", 17)):
            with (self.subTest(status=status, checkout_change=checkout_change), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                request = mac_linux_and_natedev_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                holder = guest_gate(fixture, assignment)
                granted, = consume_guest_permission(fixture, assignment, holder, proof_required=True)
                assert isinstance(granted, wire.FirstAuthorization)
                key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                claim = claim_state.ClaimIdentity(granted.claim.claim_id, assignment.episode, assignment.attempt)
                checkout = mac_linux.GuestCheckoutIdentity("guest-machine", "/fixture")
                source = mac_linux.CandidateSource("head", "commit", "tree", "main", "url", "runner",
                                                   frozenset(), ModuleCoverage.COMPLETE)
                job = GateJobResult("fixture", "test_first.py", status, 1, "")
                result = mac_linux.MacLinuxGateRun((job,), 1, 0, max_jobs=1, bundle_bytes=1, module_skips={},
                    bundle_form=mac_linux.BundleForm.FIRST, bundle_reason=mac_linux.BundleReason.FIRST_RUN)
                head = "other-head" if checkout_change == "head" else source.head
                tree = "other-tree" if checkout_change == "tree" else source.tree

                def transfer(_repo: Path, settings: mac_linux.GuestSettings, _source: mac_linux.CandidateSource,
                             guest: mac_linux.GuestRequest,
                             dispatch: mac_linux.GuestGateDispatch) -> mac_linux.MacLinuxGateRun:
                    dispatch.arm_requested = True
                    dispatch.started = mac_linux.ArmedGuestAttempt(guest["attempt"], checkout.machine_id,
                        "guest-boot", 10, settings.guest_user, checkout.checkout)
                    dispatch.settled = True
                    return result

                def send(message: wire.ExecutionReport | status_wire.PlacementStatusRequest, *,
                         deadline: float, timeout: float) -> wire.Reply:
                    self.assertGreater(deadline, time.monotonic())
                    self.assertGreater(timeout, 0)
                    reply, = fixture.server.handle_request(message)
                    return reply

                with (mock.patch.object(mac_linux, "new_run_settings", return_value=mac_linux.GuestSettings(
                          ("fixture-mac", "fixture-guest"), "fixture", 1, 60, 5, connect_attempt_limit=3)),
                      mock.patch.object(mac_linux, "candidate_source", return_value=source),
                      mock.patch.object(cloud_gate_run, "accepts_suite_mode", return_value=True),
                      mock.patch.object(mac_linux, "read_guest_checkout", return_value=checkout),
                      mock.patch.object(mac_linux, "mac_linux_reservation", return_value=nullcontext(claim)),
                      mock.patch.object(mac_linux, "consume_launch_permission", return_value=granted.claim),
                      mock.patch.object(mac_linux, "transfer_source", side_effect=transfer),
                      mock.patch.object(production_gate, "checked_git", return_value=head),
                      mock.patch.object(cloud_gate_run, "working_tree", return_value=(tree, set[str]())),
                      mock.patch.object(mac_linux, "_guest_queue_query", side_effect=send) as sent,
                      redirect_stderr(io.StringIO()) as errors):
                    verdict = mac_linux.route(fixture.root, mode=SuiteMode.GATE, full=True, module_time_limit_s=3,
                        selected=ALL_MODULES, record=RecordSelection("full"), gate_job=StepJob("gate", "fixture"),
                        assignment=assignment)
                self.assertEqual(errors.getvalue(), "")
                if checkout_change:
                    self.assertEqual(verdict, GuestGateBlocked("the checkout changed during the guest run"))
                else:
                    self.assertIs(verdict, result)
                fixture.end_owner(holder)
                fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
                _ = fixture.run_pass()
                evidence_key = fixture.server.settlement_host_keys[key]
                worker = fixture.server.host_readers[evidence_key].worker
                assert isinstance(worker, ManualEvidenceWorker)
                with mock.patch.object(process_start, "process_start", return_value=process_start.Gone()):
                    self.assertEqual(worker.probe_next(), evidence_key)
                _ = fixture.run_pass()
                closed = admission_state.read_state(fixture.state_dir).assignments[key]
                self.assertEqual(closed.state, placement.ClosedAssignment("completed"))
                self.assertEqual(closed.terminal_report, placement.TerminalAttemptReport(
                    placement.AttemptCompleted(expected_status), placement.DispatchPathSettled(), fixture.clock.now()))
                report_call, status_call = sent.call_args_list
                self.assertIsInstance(cast(object, report_call.args[0]), wire.ExecutionReport)
                self.assertEqual(status_call.args, (status_wire.PlacementStatusRequest(
                    assignment.episode, assignment.attempt, include_permission=True,
                    code_version=client.LOADED_ADMISSION_CODE_VERSION),))
                self.assertEqual(status_call.kwargs, report_call.kwargs)

    def test_a_native_mac_assignment_keeps_every_named_target_and_exclusion(self) -> None:
        with PlacementFixture() as fixture:
            _ = mac_linux_fixture(fixture, enabled="off")
            registry = fixture.root / "build_targets.conf"
            _ = registry.write_text(registry.read_text().replace("targets=", "targets=mac,", 1)
                                    + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n")
            request = placement_request(fixture)
            native, = request.constraints.candidates
            guest = mac_linux_candidate()
            local = replace(local_candidate(fixture), eligibility=placement.FixedExclusion("command"))
            request = replace(request, constraints=replace(request.constraints, candidates=(guest, native, local)))
            _ = publish_candidate(fixture, replace(request, constraints=replace(request.constraints, candidates=(native,))))
            assignment = assignment_for(fixture, request)
            self.assertEqual(assignment.destination, native.destination)
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            decoded = wire.parse_reply(wire.encode_reply(reply))
            assert isinstance(decoded, wire.ViewReply)
            running, = (row for row in decoded.reading.view.running if row.assignment_host == native.destination.host)
            self.assertEqual(running.placement_candidates, (
                placement.CandidateEligibility(guest.destination, placement.TemporaryExclusion("the guest is off")),
                placement.CandidateEligibility(native.destination, ALLOWED_HOST),
                placement.CandidateEligibility(local.destination,
                    placement.FixedExclusion("the target does not support this command"))))
            self.assertIsNone(running.confirmed_guest)
            self.assertEqual(running.mac_placement, f"{assignment.episode}/{assignment.attempt}")

    def test_blocked_provider_claim_and_cleanup_keep_local_socket_requests_responsive(self) -> None:
        for operation in ("claim", "cleanup"):
            with self.subTest(operation=operation), PlacementFixture() as fixture:
                fixture.enter_context(mock.patch.dict(os.environ, {
                    "MAC_TEST_STATE_DIR": str(fixture.root / "blocked-provider"),
                }))
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                    "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
                    + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
                request, worktree = mac_claim_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                reference = adopt_assignment(fixture, request, assignment)
                paths = claim_state.state_paths(assignment.destination.target)
                paths.directory.mkdir()
                record: mac_test.RemoteJobClaim = {"claim_id": reference.claim_id, "episode": reference.episode,
                    "attempt": reference.attempt, "submitting_session": "submitting-session",
                    "pid": request.owner.pid, "proc_start": request.owner.start_time, "remote_host": assignment.destination.host,
                    "what": "blocked provider", "worktree": str(worktree), "since": "2026-11-10T12:00:00+00:00"}
                mac_test.write_json(paths.run, record)
                before = paths.run.read_bytes()
                granted = only_admitted(fixture.connect(fixture.request()).replies())
                lock_requested = threading.Event()
                provider_lock = mac_test.locked

                def observe_lock_request(path: Path, *, deadline: float = worker_lifecycle.NO_LOCK_DEADLINE,
                                         ) -> AbstractContextManager[None]:
                    if path == paths.lock:
                        lock_requested.set()
                    return provider_lock(path, deadline=deadline)

                def adapter() -> int:
                    args = mac_test.CliArguments()
                    args.pid, args.worktree, args.remote = request.owner.pid, str(worktree), assignment.destination.host
                    args.claim_id, args.episode, args.attempt = reference.claim_id, reference.episode, reference.attempt
                    with redirect_stdout(io.StringIO()):
                        if operation == "cleanup":
                            return mac_test.command_release(args, paths)
                        return mac_test.command_claim(args, paths, watch_claim=False,
                            session=assignment.session, assignment=assignment)

                with (ThreadPoolExecutor(max_workers=2) as workers,
                      mock.patch.object(mac_test, "locked", new=observe_lock_request)):
                    with provider_lock(paths.lock):
                        pending = workers.submit(adapter)
                        LauncherHangGuard(f"Provider {operation} lock request").event(lock_requested)
                        self.assertFalse(pending.done())
                        fixture.allow_next_start()
                        for message in (wire.ViewRequest(), wire.ReleaseRequest("release-responsive", granted.reservation, 0),
                                        fixture.request()):
                            reply_guard = LauncherHangGuard(
                                f"{type(message).__name__} while provider {operation} waits for the lock")
                            replies = reply_guard.result(workers.submit(fixture.connect(message).replies))
                            self.assertTrue(replies)
                            self.assertIsInstance(replies[-1], wire.ViewReply if isinstance(message, wire.ViewRequest)
                                else wire.Ok if isinstance(message, wire.ReleaseRequest) else wire.Admitted)
                            self.assertFalse(pending.done())
                        self.assertEqual(paths.run.read_bytes(), before)
                    _ = LauncherHangGuard(f"Provider {operation} completion").result(pending)

    def test_speculative_placement_keeps_the_newest_live_candidate_and_its_local_parent_charge(self) -> None:
        cases = (
            ((("v1", 100.0, True), ("v2", 200.0, True), ("v3", 300.0, False)), "v2"),
            ((("v-a", 100.0, True), ("v-b", 100.0, True)), "v-b"),
            ((), ""),
            ((("v1", 100.0, False),), ""),
        )
        for candidates, expected in cases:
            with self.subTest(candidates=candidates), PlacementFixture() as fixture:
                parent = fixture.request(run=fixture.run_owner())
                grant = only_admitted(fixture.connect(parent).replies())
                submitted: list[wire.PlacementRequest] = []
                for episode, started, live in candidates:
                    request = replace(placement_request(fixture), episode=episode,
                        purpose=placement.SpeculativeCopy(parent.episode, started))
                    _ = publish_candidate(fixture, request, placement.TemporaryExclusion("busy"))
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    submitted.append(request)
                    if not live:
                        fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
                for request in submitted:
                    _ = publish_candidate(fixture, request)
                _ = fixture.run_pass()
                selected = [request.episode for request in submitted
                            if request.episode in fixture.server.current_assignments]
                self.assertEqual(selected, [expected] if expected else [])
                for _ in range(2):
                    _ = fixture.run_pass()
                    self.assertEqual([request.episode for request in submitted
                                      if request.episode in fixture.server.current_assignments], selected)
                self.assertEqual(set(fixture.server.reservations), {parent.episode})
                self.assertEqual(fixture.server.reservations[parent.episode].reservation_id, grant.reservation)

    def test_fixed_and_movable_waiters_share_order_after_an_approved_move(self) -> None:
        for move_to_head in (False, True):
            with self.subTest(move_to_head=move_to_head), PlacementFixture() as fixture:
                fixture.free(0)
                fixture.hold_starts()
                fixed = fixture.request(since=fixture.clock.now() - 60, run=fixture.run_owner())
                movable = placement_request(fixture, since=fixture.clock.now() - 10)
                movable = replace(movable, constraints=replace(movable.constraints,
                    candidates=(local_candidate(fixture),)))
                labels = {fixed.identity.session_id: UnitLabels("older", unit="older"),
                          movable.identity.session_id: UnitLabels("movable", unit="movable")}
                with mock.patch.object(gate, "session_units", return_value=labels):
                    self.assertIsInstance(fixture.connect(fixed).replies()[-1], wire.Wait)
                    self.assertIsInstance(fixture.connect(movable).replies()[-1], wire.PlacementWait)
                    view, = fixture.connect(wire.ViewRequest()).replies()
                    self.assertIsInstance(view, wire.ViewReply)
                    assert isinstance(view, wire.ViewReply)
                    self.assertEqual([row.pid for row in view.reading.view.waiting],
                                     [fixed.owner.pid, movable.owner.pid])
                    places = dict(fixture.server.run_places)
                    if move_to_head:
                        moves = fixture.approve_move(movable.owner.pid, words="the user", unit="movable")
                        self.assertEqual(len(moves.moves), 1)
                    view, = fixture.connect(wire.ViewRequest()).replies()
                    assert isinstance(view, wire.ViewReply)
                    expected = ([movable.owner.pid, fixed.owner.pid] if move_to_head
                                else [fixed.owner.pid, movable.owner.pid])
                    self.assertEqual([row.pid for row in view.reading.view.waiting], expected)
                    self.assertEqual(fixture.server.run_places, places)
                    fixture.free(60 * GIB)
                    write_pressure_reading(fixture.root / "pressure")
                    _ = fixture.run_pass()
                    self.assertEqual(set(fixture.server.reservations),
                                     {movable.episode if move_to_head else fixed.episode})
                    if move_to_head:
                        granted, = fixture.connect(movable).replies()
                        self.assertIsInstance(granted, wire.LocalPlacementGranted)

    def test_each_step_carries_its_request_route_into_the_waiting_and_running_views(self) -> None:
        with PlacementFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            local = placement_request(fixture, since=fixture.clock.now() - 60)
            mac = local.constraints.candidates[0]
            local_files = target_config.LocalRequired("requires local files")
            local = replace(local, prerequisite=placement.TokenNotRequired(),
                constraints=replace(local.constraints, candidates=(local_candidate(fixture),
                    replace(mac, eligibility=placement.FixedExclusion(local_files.reason)))))
            # A caller pins no machine (L2602 part a); the macos fact gives the Mac-only route.
            pinned = placement_request(fixture, since=fixture.clock.now() - 30)
            pinned = with_route_fields(pinned, target_config.MAC_ONLY)
            routed = placement_request(fixture, since=fixture.clock.now() - 10)
            routed = replace(routed, constraints=replace(routed.constraints,
                candidates=(local_candidate(fixture), replace(mac, eligibility=placement.FixedExclusion("linux_only")))))
            for request in (local, pinned, routed):
                self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            self.assertEqual([(row.pid, row.route) for row in view.reading.view.waiting],
                             [(local.owner.pid, local_files), (pinned.owner.pid, target_config.MAC_ONLY),
                              (routed.owner.pid, target_config.LocalRequired("linux_only"))])
            fixture.free(60 * GIB)
            write_pressure_reading(fixture.root / "pressure")
            _ = fixture.run_pass()
            granted, = fixture.connect(local).replies()
            self.assertIsInstance(granted, wire.LocalPlacementGranted)
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            self.assertEqual([step.route for step in view.reading.view.running if step.pid == local.owner.pid],
                             [local_files])

    def test_token_readiness_blocks_local_memory_but_allows_remote_placement(self) -> None:
        cases = ((False, False, False, True), (True, False, False, True),
                 (False, True, False, True), (True, True, False, True),
                 (True, True, True, True), (True, True, True, False), (True, False, True, True))
        for remote_ready, local_first, unchecked, available_after_check in cases:
            with self.subTest(remote_ready=remote_ready, local_first=local_first,
                              unchecked=unchecked, available_after_check=available_after_check), PlacementFixture() as fixture:
                request = placement_request(fixture)
                _ = publish_candidate(fixture, request, ALLOWED_HOST if remote_ready
                                      else placement.TemporaryExclusion("disk"))
                local = local_candidate(fixture)
                candidates = ((local, *request.constraints.candidates) if local_first
                              else (*request.constraints.candidates, local))
                prerequisite = (placement.TokenRequired(placement.TokenReadinessUnchecked())
                                if unchecked else placement.TokenRequired())
                request = replace(request, prerequisite=prerequisite, constraints=replace(
                    request.constraints, candidates=candidates))
                reply, = fixture.connect(request).replies()
                remote_selected = remote_ready and not (unchecked and local_first)
                self.assertIsInstance(reply, wire.Assignment if remote_selected else wire.PlacementWait)
                self.assertEqual(fixture.caller_reservations(), {})
                if remote_selected:
                    assert isinstance(reply, wire.Assignment)
                    self.assertEqual(reply.assignment.destination.provider, "mac")
                else:
                    confirmed = (placement.TokenHeld() if available_after_check else
                                 placement.TokenRequired(placement.TokenUnavailable()))
                    _ = fixture.connect(wire.PrerequisiteReport(
                        "token-checked", request.episode, request.owner, confirmed)).replies()
                    reply, = fixture.connect(request).replies()
                    if available_after_check:
                        self.assertIsInstance(reply, wire.LocalPlacementGranted)
                        self.assertEqual(set(fixture.server.reservations), {request.episode})
                    else:
                        self.assertIsInstance(reply, wire.Assignment)
                        assert isinstance(reply, wire.Assignment)
                        self.assertEqual(reply.assignment.destination.provider, "mac")
                        self.assertEqual(fixture.caller_reservations(), {})

    def test_released_local_grants_cannot_authorize_a_replayed_step(self) -> None:
        for ending in ("release", "cancel"):
            with self.subTest(ending=ending), PlacementFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, constraints=replace(request.constraints,
                    candidates=(local_candidate(fixture),)))
                granted, = fixture.connect(request).replies()
                self.assertIsInstance(granted, wire.LocalPlacementGranted)
                assert isinstance(granted, wire.LocalPlacementGranted)
                key = execution_identity.attempt_key(granted.assignment.episode, granted.assignment.attempt)
                self.assertIsInstance(fixture.server.assignments[key].permission, placement.PermissionConsumed)
                if ending == "release":
                    fixture.release(granted.grant)
                else:
                    self.assertEqual(fixture.server.handle_request(wire.CancelPlacement(
                        "cancel-consumed-local", request.episode, request.owner, "the call was interrupted")), [wire.Ok()])
                    self.assertIsInstance(fixture.server.assignments[key].state, placement.ClosedAssignment)
                self.assertEqual(fixture.caller_reservations(), {})
                replay, = fixture.connect(request).replies()
                self.assertNotIsInstance(replay, wire.LocalPlacementGranted)

    def test_completed_placed_gate_allows_a_younger_gate_while_its_caller_lives(self) -> None:
        with PlacementFixture() as fixture:
            base = placement_request(fixture)
            request = replace(base, constraints=replace(base.constraints,
                candidates=(local_candidate(fixture),), command_kind="final"),
                profile=replace(base.profile, step="gate"), identity=replace(base.identity, step="gate"))
            granted, = fixture.connect(request).replies()
            assert isinstance(granted, wire.LocalPlacementGranted)
            fixture.release(granted.grant)
            fixture.clock.advance(60)
            fixture.allow_next_start()
            younger = fixture.request(step="gate")
            _ = only_admitted(fixture.server.handle_request(younger))
            assert isinstance(request.run, wire.RunIdentity)
            self.assertIn(records.run_owner(request.run.pid, request.run.start_time), fixture.server.run_places)

    def test_younger_run_logs_once_inside_a_placed_gate_gap(self) -> None:
        with PlacementFixture() as fixture:
            base = placement_request(fixture)
            assert isinstance(base.local, wire.LocalAdmissionContext)
            request = replace(base, constraints=replace(base.constraints,
                candidates=(local_candidate(fixture),), command_kind="final"),
                profile=replace(base.profile, step="gate"), identity=replace(base.identity, step="gate"),
                local=replace(base.local, sidecar=str(fixture.root / "gate.cgroup")))
            granted, = fixture.connect(request).replies()
            assert isinstance(granted, wire.LocalPlacementGranted)
            fixture.release(granted.grant)
            fixture.allow_next_start()
            slot, = fixture.server.slots.values()
            self.assertGreater(gate.between_steps(slot).expires_at, fixture.clock.now())
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            younger_run = fixture.run_owner()
            younger = fixture.request(run=younger_run, step="gate")
            with redirect_stderr(io.StringIO()) as journal:
                grant = only_admitted(fixture.server.handle_request(younger))
                self.assertEqual(only_admitted(fixture.server.handle_request(younger)), grant)
                _ = fixture.run_pass()
            lines = [line for line in journal.getvalue().splitlines() if "started in the gate gap" in line]
            expected = (f"memory admission: run {younger_run.pid}:{younger_run.start_time} "
                        f"started in the gate gap of {run.pid}:{run.start_time} "
                        f"for fixture on {fixture.server.host}")
            self.assertEqual(lines, [expected])

    def inherited_gate_on_ssh(self, fixture: PlacementFixture) -> wire.PlacementRequest:
        from scripts.build_queue.test_place_take import failed_run, place_rules

        place_rules(fixture)
        _, failed = failed_run(fixture)
        fixture.allow_next_start()
        base = mac_linux_and_natedev_request(fixture)
        assert isinstance(base.local, wire.LocalAdmissionContext)
        request = replace(base, constraints=replace(base.constraints, command_kind="final"),
            profile=replace(base.profile, step="gate"),
            identity=replace(base.identity, step="gate", unit=failed.identity.unit, job=failed.identity.job),
            local=replace(base.local, sidecar=str(fixture.root / "gate.cgroup")))
        run = request.run
        assert isinstance(run, wire.RunIdentity)
        self.assertGreater(request.since, failed.since)
        _ = publish_candidate(fixture, request)
        return request

    def test_younger_run_logs_the_gate_gap_after_an_ssh_prelaunch_refusal(self) -> None:
        from scripts.build_queue.test_place_take import unit_place

        with (PlacementFixture() as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = self.inherited_gate_on_ssh(fixture)
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            remote = assignment_for(fixture, request)
            self.assertEqual(remote.destination.provider, "ssh")
            holder = guest_gate(fixture, remote)
            authorized, = consume_guest_permission(fixture, remote, holder)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            self.assertEqual(unit_place(fixture, run).took_place, "failed")
            # End the remote start hold before the settlement probe reads the assignment.
            _ = fixture.run_pass()
            refused, = fixture.server.handle_request(wire.ExecutionReport(
                "ssh-prelaunch-refused", remote, authorized.claim, execution_identity.ExecutionNotStarted(),
                placement.PrelaunchRefused("disk"), placement.DispatchPathSettled()))
            assert isinstance(refused, wire.DispatchStatus), refused
            write_guest_no_start_proof(fixture, authorized.claim)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(remote.episode, remote.attempt)
            key = fixture.server.settlement_host_keys[attempt]
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            self.assertIsInstance(worker.dispatch_observations[attempt].result, placement.DispatchPathSettled)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[attempt].state, placement.ClosedAssignment("disk"))
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion("disk"))
            _ = fixture.run_pass()
            local, = fixture.server.handle_request(request)
            assert isinstance(local, wire.LocalPlacementGranted), local
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            fixture.release(local.grant)
            fixture.allow_next_start()
            slot, = fixture.server.slots.values()
            self.assertGreater(gate.between_steps(slot).expires_at, fixture.clock.now())

            younger_run = fixture.run_owner()
            younger = fixture.request(run=younger_run, step="gate")
            with redirect_stderr(io.StringIO()) as journal:
                _ = only_admitted(fixture.server.handle_request(younger))
            lines = [line for line in journal.getvalue().splitlines() if "started in the gate gap" in line]
            expected = (f"memory admission: run {younger_run.pid}:{younger_run.start_time} "
                        f"started in the gate gap of {run.pid}:{run.start_time} "
                        f"for fixture on {fixture.server.host}")
            self.assertEqual(lines, [expected])

    def test_local_gate_saves_inherited_rank_while_ssh_no_start_settlement_is_pending(self) -> None:
        from scripts.build_queue.test_place_take import unit_place

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = self.inherited_gate_on_ssh(fixture)
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            rank_key = records.run_owner(run.pid, run.start_time)
            remote = assignment_for(fixture, request)
            holder = guest_gate(fixture, remote)
            self.assertIsInstance(consume_guest_permission(fixture, remote, holder, proof_required=True)[0],
                                  wire.FirstAuthorization)
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            self.assertEqual(unit_place(fixture, run).took_place, "failed")
            rank = fixture.server.run_places[rank_key]
            self.assertLess(rank.since, request.since)
            self.assertEqual((rank.move_id, rank.repository), ("", ""))
            fixture.end_owner(holder)
            refused, = fixture.server.handle_request(wire.ClaimFailure(
                "guest-did-not-start", remote, placement.MAC_LINUX_START_UNCONFIRMED))
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertIsInstance(refused.retry, placement.RetryAt)

            _ = publish_candidate(fixture, request)
            local, = fixture.server.handle_request(request)
            assert isinstance(local, wire.LocalPlacementGranted), local
            attempt = execution_identity.attempt_key(remote.episode, remote.attempt)
            self.assertEqual(fixture.server.assignments[attempt].state, placement.CurrentAssignment())
            saved = fixture.server.run_places[rank_key]
            self.assertEqual(saved.since, rank.since)
            self.assertTrue(saved.move_id)
            self.assertEqual(saved.repository, "fixture")

    def test_a_run_leaves_after_its_unconfirmed_guest_settles_and_not_before(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = self.inherited_gate_on_ssh(fixture)
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            remote = assignment_for(fixture, request)
            holder = guest_gate(fixture, remote)
            authorized, = consume_guest_permission(fixture, remote, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            fixture.end_owner(holder)
            # natedev has no room, so the run waits after the guest.
            fixture.free(0)
            fixture.hold_starts()
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion("disk"))
            _ = fixture.server.handle_request(wire.ClaimFailure(
                "guest-did-not-start", remote, placement.MAC_LINUX_START_UNCONFIRMED))
            self.assertNotIn(request.episode, fixture.server.current_assignments)
            withdraw = wire.RunWithdrawRequest("early", run, request.identity.unit)
            self.assertIsInstance(fixture.server.handle_request(withdraw)[0], wire.Refused)

            write_guest_no_start_proof(fixture, authorized.claim)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(remote.episode, remote.attempt)
            key = fixture.server.settlement_host_keys[attempt]
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)
            self.assertEqual(fixture.server.handle_request(replace(withdraw, request_id="after")), [wire.Ok()])

    def test_local_gate_saves_inherited_rank_after_a_silent_guest_proves_no_start(self) -> None:
        self.assert_local_gate_saves_rank_after_guest_settlement(journal_unreadable=False)

    def test_local_gate_saves_inherited_rank_when_the_settled_guest_journal_is_unreadable(self) -> None:
        self.assert_local_gate_saves_rank_after_guest_settlement(journal_unreadable=True)

    def test_local_gate_saves_inherited_rank_after_coordinator_requested_no_start_settlement(self) -> None:
        self.assert_local_gate_saves_rank_after_guest_settlement(journal_unreadable=False, coordinator_request=True)

    def assert_local_gate_saves_rank_after_guest_settlement(
            self, *, journal_unreadable: bool, coordinator_request: bool = False) -> None:
        from scripts.build_queue.test_place_take import unit_place

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = self.inherited_gate_on_ssh(fixture)
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            remote = assignment_for(fixture, request)
            holder = guest_gate(fixture, remote)
            authorized, = consume_guest_permission(fixture, remote, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            self.assertEqual(unit_place(fixture, run).took_place, "failed")
            rank_key = records.run_owner(run.pid, run.start_time)
            rank = fixture.server.run_places[rank_key]
            self.assertLess(rank.since, request.since)
            self.assertEqual((rank.move_id, rank.repository), ("", ""))
            _ = fixture.run_pass()
            fixture.end_owner(holder)
            if coordinator_request:
                self.assertEqual(fixture.server.handle_request(wire.SettlementRequest(remote)), [wire.Ok()])
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            write_guest_no_start_proof(fixture, authorized.claim)
            attempt = execution_identity.attempt_key(remote.episode, remote.attempt)
            key = fixture.server.settlement_host_keys[attempt]
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            proof = worker.dispatch_observations[attempt].result
            fixture.hold_starts()
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion("disk"))
            _ = fixture.run_pass()
            settled = fixture.server.assignments[attempt]
            reason = admission_state.GUEST_SETTLEMENT_REQUESTED.reason
            self.assertEqual(settled.state, placement.ClosedAssignment(reason))
            assert isinstance(settled.terminal_report, placement.TerminalAttemptReport), settled
            self.assertEqual(settled.terminal_report.path, placement.DispatchPathSettled())
            self.assertNotIn(request.episode, fixture.server.reservations)
            reply, = fixture.server.handle_request(status_wire.PlacementStatusRequest(
                remote.episode, remote.attempt, include_permission=True))
            assert isinstance(reply, status_wire.PlacementStatusReply), reply
            assert isinstance(reply.status, status_wire.KnownPlacementStatus), reply
            self.assertEqual(reply.status.report, replace(settled.terminal_report,
                                                         outcome=admission_state.GUEST_SETTLEMENT_REQUESTED))
            if journal_unreadable:
                journal = mac_linux_end_proof_journal()
                journal.unlink()
                journal.mkdir()

            write_pressure_reading(fixture.readings.pressure_path)
            _ = fixture.run_pass()
            local, = fixture.server.handle_request(request)
            assert isinstance(local, wire.LocalPlacementGranted), local
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)
            saved = fixture.server.run_places[rank_key]
            self.assertEqual(saved.since, rank.since)
            self.assertTrue(saved.move_id)
            self.assertEqual(saved.repository, "fixture")
            self.assertIsInstance(proof, service.GuestNoStartSettled)
            self.assertEqual(settled.terminal_report.outcome, placement.PrelaunchRefused(reason))

    def test_local_gate_does_not_save_inherited_rank_after_a_started_ssh_attempt_is_lost(self) -> None:
        from scripts.build_queue.test_place_take import unit_place

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = self.inherited_gate_on_ssh(fixture)
            run = request.run
            assert isinstance(run, wire.RunIdentity)
            rank_key = records.run_owner(run.pid, run.start_time)
            remote = assignment_for(fixture, request)
            holder = guest_gate(fixture, remote)
            authorized, = consume_guest_permission(fixture, remote, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                "mac-linux", "guest-boot", "guest-machine", remote.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("started", remote, authorized.claim, observed))
            attempt = execution_identity.attempt_key(remote.episode, remote.attempt)
            self.assertIsInstance(fixture.server.assignments[attempt].confirmed_guest_start, records.ConfirmedGuestStart)
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            self.assertEqual(unit_place(fixture, run).took_place, "failed")
            rank = fixture.server.run_places[rank_key]
            self.assertLess(rank.since, request.since)
            self.assertEqual((rank.move_id, rank.repository), ("", ""))
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus), closed
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))

            _ = publish_candidate(fixture, request)
            local, = fixture.server.handle_request(request)
            assert isinstance(local, wire.LocalPlacementGranted), local
            saved = fixture.server.run_places[rank_key]
            self.assertEqual(saved.since, rank.since)
            self.assertEqual((saved.move_id, saved.repository), ("", ""))

    def test_a_repeated_placement_request_runs_no_pass_before_the_next_due_pass(self) -> None:
        # A verify client asks again with the same request and a new estimate time; that changes no decision (L2074).
        with PlacementFixture() as fixture:
            fixture.free(0)
            request = placement_request(fixture)
            assert isinstance(request.profile, records.StepProfile)
            request = replace(request, profile=replace(request.profile, estimated_at=fixture.clock.now()),
                              constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            server = fixture.server
            first = server.handle_request(request)[-1]
            self.assertIsInstance(first, wire.PlacementWait)
            fixture.clock.advance(0.5)
            later = replace(request, profile=replace(request.profile, estimated_at=fixture.clock.now()))
            for name, repeat in (("new estimate time", later), ("same bytes after an input event", later)):
                with self.subTest(name):
                    server.input_event_count += 1
                    with mock.patch.object(server, "run_pass", wraps=server.run_pass) as passes:
                        reply = server.handle_request(repeat)[-1]
                    passes.assert_not_called()
                    self.assertEqual(reply, first)
                    self.assertGreater(server.next_pass, fixture.clock.monotonic())
                    self.assertEqual(server.placement_requests[request.episode].profile, later.profile)
            # A changed request still runs a pass at once.
            changed = replace(later, profile=replace(later.profile, peak=replace(later.profile.peak, bytes=later.profile.peak.bytes + GIB)))
            with mock.patch.object(server, "run_pass", wraps=server.run_pass) as passes:
                _ = server.handle_request(changed)
            passes.assert_called_once()

    def test_a_new_estimate_time_or_caller_version_alone_writes_no_state(self) -> None:
        # List 203: these two values made 93 percent of the state.json writes, and a restart needs neither.
        with PlacementFixture() as fixture:
            fixture.free(0)
            request = placement_request(fixture)
            assert isinstance(request.profile, records.StepProfile)
            request = replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            server = fixture.server
            self.assertIsInstance(server.handle_request(request)[-1], wire.PlacementWait)
            # A repeat reads no landing test, so it keeps the mark that the last pass gave the place.
            key, saved_place = next(iter(server.places.items()))
            server.places[key] = replace(saved_place, landing_merge=True)
            server.persist()
            before = fixture.state_text()
            fixture.clock.advance(0.5)
            later = replace(request, profile=replace(request.profile, estimated_at=fixture.clock.now()))
            _ = server.handle_request(later)
            caller = records.run_owner(request.owner.pid, request.owner.start_time)
            server.caller_versions[caller] = "newer-version"
            server.persist()
            self.assertEqual(server.placement_requests[request.episode].profile, later.profile)
            self.assertEqual(fixture.state_text(), before)
            # Another change of the same request goes to disk at once, and takes the two values with it.
            peak = replace(later.profile.peak, bytes=later.profile.peak.bytes + GIB)
            changed = replace(later, profile=replace(later.profile, peak=peak))
            _ = server.handle_request(changed)
            server.persist()
            saved = admission_state.read_state(fixture.state_dir)
            self.assertEqual(saved.placement_requests[request.episode].profile, changed.profile)
            self.assertEqual(saved.caller_versions[caller], "newer-version")

    def test_a_reload_saves_the_newest_estimate_time_and_caller_version(self) -> None:
        with PlacementFixture() as fixture:
            fixture.free(0)
            request = placement_request(fixture)
            assert isinstance(request.profile, records.StepProfile)
            request = replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            server = fixture.server
            _ = server.handle_request(request)
            fixture.clock.advance(0.5)
            later = replace(request, profile=replace(request.profile, estimated_at=fixture.clock.now()))
            _ = server.handle_request(later)
            caller = records.run_owner(request.owner.pid, request.owner.start_time)
            server.caller_versions[caller] = "newer-version"
            before = fixture.state_text()
            server.persist()
            self.assertEqual(fixture.state_text(), before)
            server.pending_reload = service.PendingReload(service.NoConnection(), "fixture", "a test reload")
            with redirect_stderr(io.StringIO()):
                server.run_once(0)
            self.assertTrue(server.stopped)
            saved = admission_state.read_state(fixture.state_dir)
            self.assertEqual(saved.placement_requests, server.placement_requests)
            self.assertEqual(saved.placement_request_digests, server.placement_request_digests)
            self.assertEqual(saved.caller_versions[caller], "newer-version")

    def test_a_crash_at_each_point_of_a_run_loses_only_what_its_next_send_gives(self) -> None:
        def needed(state: admission_state.ServiceState | service.AdmissionServer) -> dict[str, str]:
            """Encode the state of each run without its estimate time, the digest of that request and caller versions."""
            values: dict[str, str] = {name: wire.encode_record(value) for name, value in (
                ("reservations", state.reservations), ("places", state.places), ("ledger", dict(state.ledger.items())),
                ("run_places", state.run_places), ("assignments", state.assignments),
                ("current_assignments", state.current_assignments), ("held_places", state.held_places),
                ("queue_pins", state.queue_pins), ("run_steps", state.run_steps), ("moves", state.moves))}
            for episode, request in state.placement_requests.items():
                profile = request.profile
                assert isinstance(profile, records.StepProfile)
                values["request " + episode] = wire.encode_record(replace(request, profile=replace(profile, estimated_at=0)))
            return values

        def crash(point: str) -> None:
            with self.subTest(point):
                server = fixture.server
                live = needed(server)
                self.assertEqual(needed(admission_state.read_state(fixture.state_dir)), live)
                fixture.restart()
                self.assertIsNot(fixture.server, server)
                self.assertEqual(fixture.server.assignments.keys(), server.assignments.keys())
                self.assertEqual(fixture.server.placement_requests.keys(), server.placement_requests.keys())

        def send_again() -> wire.PlacementRequest:
            fixture.clock.advance(0.5)
            assert isinstance(request.profile, records.StepProfile)
            return replace(request, profile=replace(request.profile, estimated_at=fixture.clock.now()))

        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            place, = fixture.server.handle_request(request)
            self.assertIsInstance(place, wire.PlacementWait)
            crash("the first wait")
            self.assertIsInstance(fixture.server.handle_request(send_again())[-1], wire.PlacementWait)
            _ = fixture.server.handle_request(send_again())
            fixture.server.persist()
            crash("a newer estimate time that is not on disk")
            request = send_again()
            self.assertIsInstance(fixture.server.handle_request(request)[-1], wire.PlacementWait)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            crash("the assignment")
            claim = adopt_assignment(fixture, request, assignment)
            self.assertEqual(assignment_for(fixture, request), assignment)
            authorized, = fixture.server.handle_request(consume_permission("launch", assignment, claim))
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            crash("the launch permission")
            again, = fixture.server.handle_request(consume_permission("launch", assignment, claim))
            self.assertNotIsInstance(again, wire.FirstAuthorization)
            crash("the repeated launch permission")

    def test_restart_requires_token_confirmation_before_a_local_grant(self) -> None:
        with PlacementFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            request = placement_request(fixture)
            request = replace(request, prerequisite=placement.TokenHeld(), constraints=replace(
                request.constraints, candidates=(local_candidate(fixture),)))
            self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
            places = dict(fixture.server.run_places)
            fixture.restart()
            fixture.free(60 * GIB)
            write_pressure_reading(fixture.root / "pressure")
            self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
            self.assertEqual(fixture.caller_reservations(), {})
            self.assertEqual(fixture.server.run_places, places)
            _ = fixture.connect(wire.PrerequisiteReport(
                "token-reconfirmed", request.episode, request.owner, placement.TokenHeld())).replies()
            self.assertIsInstance(fixture.connect(request).replies()[-1], wire.LocalPlacementGranted)
            self.assertEqual(set(fixture.server.reservations), {request.episode})

    def test_a_placement_whose_client_stopped_keeps_its_place_and_lets_the_row_behind_start(self) -> None:
        # A live client asks again within one waiting pass, so two refresh times of silence mean it stopped (List 1188).
        for client_asks_again in (False, True):
            with self.subTest(client_asks_again=client_asks_again), PlacementFixture() as fixture, \
                    mock.patch.object(alert_switch, "allowed", return_value=True):
                refresh = records.read_memory_config().policy.timing.estimate_refresh_seconds
                fixture.free(60 * GIB)
                write_pressure_reading(fixture.root / "pressure")
                head = placement_request(fixture, since=fixture.clock.now() - 60)
                assert isinstance(head.profile, records.StepProfile)
                head = replace(head, profile=replace(head.profile, estimated_at=fixture.clock.now() - 10 * refresh),
                               constraints=replace(head.constraints, candidates=(local_candidate(fixture),)))
                behind = fixture.request(since=fixture.clock.now() - 10, need=GIB)
                with mock.patch.object(fixture.server.no_client_alert_send, "send", return_value=True) as sent:
                    self.assertIsInstance(fixture.server.handle_request(head)[-1], wire.PlacementWait)
                    self.assertIsInstance(fixture.server.handle_request(behind)[-1], wire.Wait)
                    fixture.clock.advance(2 * refresh - 1)
                    if client_asks_again:
                        _ = fixture.server.handle_request(head)
                    fixture.clock.advance(1)
                    _ = fixture.server.handle_request(replace(behind, profile=replace(behind.profile,
                                                                                     estimated_at=fixture.clock.now())))
                    _ = fixture.run_pass()
                    _ = fixture.run_pass()
                    for thread in threading.enumerate():
                        if thread.name == "admission-no-client-alert":
                            thread.join(TEST_HANG_GUARD_SECS)
                    self.assertIn(head.episode, fixture.server.waiters)
                    if client_asks_again:
                        self.assertNotIn(behind.episode, fixture.server.reservations)
                        sent.assert_not_called()
                    else:
                        self.assertIn(behind.episode, fixture.server.reservations)
                        sent.assert_called_once()
                        recipient, message = cast(tuple[str, str], sent.call_args.args)
                        self.assertEqual(recipient, f"session:{head.identity.session_id}")
                        self.assertIn("has not asked the queue since", message)

    def test_the_no_client_notice_reaches_a_staff_member_by_its_staff_address(self) -> None:
        # A Codex worker's thread id is no Claude conversation, so a session address failed for it.
        session = "01a243b8-ac30-7563-a149-efae870a0e1a"
        def members(member: mock.NonCallableMock | None) -> mock.NonCallableMock:
            return mock.NonCallableMock(spec=staff.StaffSnapshot, **{"by_member_reference.return_value": member})

        cases: tuple[tuple[str, object, str], ...] = (
            ("staff member", members(mock.NonCallableMock(id="worker-port")), "staff:worker-port"),
            ("no staff row", members(None), f"session:{session}"),
            ("staff unreadable", staff.StaffUnreadable("fixture"), f"session:{session}"))
        for name, snapshot, address in cases:
            with self.subTest(name), mock.patch.object(records, "queue_staff", return_value=snapshot):
                self.assertEqual(service.run_owner_address(session), address)

    def test_a_service_reload_does_not_restart_the_silent_time_of_a_stopped_client(self) -> None:
        # The head's client asks at 0 and then stops. Times are in estimate refresh times (List 1188).
        # After a reload, the service counts from the head's estimate, but gives each client one refresh time to ask.
        cases = (("no reload", (), 0.0, 2.0), ("one reload in the middle", (0.5,), 0.0, 2.0),
                 ("two reloads 20 minutes apart", (1.5, 3.5), 0.0, 2.5),
                 ("an old estimate and a reload", (0.5,), -10.0, 1.5))
        for name, reloads, estimate, start in cases:
            with self.subTest(name), PlacementFixture() as fixture, \
                    mock.patch.object(alert_switch, "allowed", return_value=True):
                refresh = records.read_memory_config().policy.timing.estimate_refresh_seconds
                begin = fixture.clock.now()
                fixture.free(60 * GIB)
                write_pressure_reading(fixture.root / "pressure")
                running = fixture.request(since=begin - 120, need=40 * GIB)
                self.assertIsInstance(fixture.server.handle_request(running)[-1], wire.Admitted)
                head = placement_request(fixture, since=begin - 60)
                profile = fixture.request(need=30 * GIB).profile  # beside the running step, only the row behind fits
                assert isinstance(profile, records.StepProfile)
                head = replace(head, profile=replace(profile, estimated_at=begin + estimate * refresh),
                               constraints=replace(head.constraints, candidates=(local_candidate(fixture),)))
                behind = fixture.request(since=begin - 10, need=GIB)
                self.assertIsInstance(fixture.server.handle_request(head)[-1], wire.PlacementWait)

                def behind_starts_at(at: float) -> bool:
                    for reload in reloads:
                        if fixture.clock.now() < begin + reload * refresh <= begin + at:
                            fixture.clock.advance(begin + reload * refresh - fixture.clock.now())
                            fixture.restart()
                    fixture.clock.advance(begin + at - fixture.clock.now())
                    with mock.patch.object(fixture.server.no_client_alert_send, "send", return_value=True):
                        _ = fixture.server.handle_request(replace(behind, profile=replace(
                            behind.profile, estimated_at=fixture.clock.now())))
                        _ = fixture.run_pass()
                        _ = fixture.run_pass()
                        for thread in threading.enumerate():
                            if thread.name == "admission-no-client-alert":
                                thread.join(TEST_HANG_GUARD_SECS)
                    return behind.episode in fixture.server.reservations

                self.assertFalse(behind_starts_at(start * refresh - 1))
                self.assertTrue(behind_starts_at(start * refresh))
                self.assertIn(head.episode, fixture.server.waiters)

    def test_a_head_keeps_its_local_place_while_a_mac_start_is_pending(self) -> None:
        hold_seconds = 600
        for ending in ("busy before authorization", "busy after authorization", "busy with stale local evidence",
                       "busy after estimate expiry", "confirmed", "time limit", "time limit with slot", "caller death"):
            with self.subTest(ending=ending), PlacementFixture() as fixture:
                refresh_seconds = 5 if ending == "busy after estimate expiry" else hold_seconds + 60
                fixture.configure(estimate_refresh_seconds=refresh_seconds, remote_start_hold_seconds=hold_seconds)
                head = placement_request(fixture, since=fixture.clock.now() - 60)
                slot_key = ""
                if ending == "time limit with slot":
                    run = fixture.run_owner()
                    slot_key = fixture.finish_step(fixture.request(run=run, need=16 * GIB)).reservation
                    head = replace(head, run=run)
                    fixture.free(11 * GIB)
                if ending == "busy after estimate expiry":
                    assert isinstance(head.profile, records.StepProfile)
                    head = replace(head, profile=replace(head.profile,
                        estimated_at=fixture.clock.now() - refresh_seconds + 1))
                head = replace(head, constraints=replace(head.constraints,
                    candidates=(*head.constraints.candidates, local_candidate(fixture))))
                local_only = replace(head, constraints=replace(head.constraints, candidates=(local_candidate(fixture),)))
                stale_local = ending in ("busy with stale local evidence", "busy after estimate expiry")
                if stale_local:
                    fixture.server.background_local_evidence = True
                    _ = publish_candidate(fixture, local_only)
                _ = publish_candidate(fixture, head)
                remote = assignment_for(fixture, head)
                self.assertEqual(remote.destination.provider, "mac")
                if slot_key:
                    self.assertIsInstance(fixture.server.slots[slot_key], records.ContinuationSlot)

                later = local_cargo_request(fixture)
                if not slot_key:
                    # The later row fits alone but not beside the head's need, so it waits (List 705).
                    assert isinstance(later.profile, records.StepProfile)
                    later = replace(later, profile=replace(later.profile,
                        peak=replace(later.profile.peak, bytes=50 * GIB)))
                if stale_local:
                    fixture.clock.advance(2 * records.read_memory_config().waiting_pass_seconds + 1)
                    _ = publish_candidate(fixture, later)
                    key = fixture.server.host_evidence_key(local_only, local_only.constraints.candidates[0].destination)
                    self.assertIsInstance(fixture.server.host_evidence(key), placement.StaleHostEvidence)

                reply, = fixture.connect(later).replies()
                self.assertIsInstance(reply, wire.PlacementWait)
                self.assertEqual(fixture.caller_reservations(), {})
                self.assertEqual(fixture.queue_pids(), [head.owner.pid, later.owner.pid])
                snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
                assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
                self.assertEqual([row["pid"] for _, row in snapshot.inputs.ordered], [head.owner.pid, later.owner.pid])
                self.assertEqual(snapshot.inputs.pending_remote_starts, frozenset({
                    records.run_owner(head.owner.pid, head.owner.start_time)}))

                claim = adopt_assignment(fixture, head, remote)
                if ending in ("busy after authorization", "busy after estimate expiry", "confirmed",
                               "time limit", "time limit with slot"):
                    authorized, = fixture.connect(consume_permission("mac-authorized", remote, claim)).replies()
                    self.assertIsInstance(authorized, wire.FirstAuthorization)
                    if ending == "busy after estimate expiry":
                        fixture.clock.advance(1)
                    _ = fixture.run_pass()
                    self.assertEqual(fixture.caller_reservations(), {})

                if ending.startswith("busy"):
                    if not stale_local:
                        _ = publish_candidate(fixture, local_only)
                    _ = publish_candidate(fixture, head, placement.TemporaryExclusion("busy"))
                    before_authorization = ending in ("busy before authorization", "busy with stale local evidence")
                    refusal = (wire.ClaimFailure("mac-busy", remote, "busy") if before_authorization
                        else wire.ExecutionReport("mac-busy", remote, claim, execution_identity.ExecutionNotStarted(),
                            placement.PrelaunchRefused("busy"), placement.DispatchPathSettled()))
                    refused, = fixture.connect(refusal).replies()
                    assert isinstance(refused, wire.DispatchStatus)
                    self.assertEqual(refused.state, placement.ClosedAssignment("busy"))

                    if stale_local:
                        _ = publish_candidate(fixture, later)
                        waiting, = fixture.connect(later).replies()
                        self.assertIsInstance(waiting, wire.PlacementWait)
                        self.assertEqual(fixture.caller_reservations(), {})
                        self.assertEqual(fixture.queue_pids(), [head.owner.pid, later.owner.pid])
                        _ = publish_candidate(fixture, local_only)
                    if ending == "busy after estimate expiry":
                        waiting, = fixture.connect(head).replies()
                        assert isinstance(waiting, wire.PlacementWait) and isinstance(waiting.wait, wire.Wait)
                        reason = waiting.wait.reason
                        cause = reason.cause if isinstance(reason, records.HeadAdmissionStatus) else reason
                        self.assertIsInstance(cause, records.EstimateExpired)
                        self.assertEqual((waiting.position, waiting.since), (1, head.since))
                        self.assertEqual(fixture.queue_pids(), [head.owner.pid, later.owner.pid])
                        self.assertEqual(fixture.caller_reservations(), {})
                        assert isinstance(head.profile, records.StepProfile)
                        assert isinstance(head.run, wire.RunIdentity)
                        estimate = replace(fixture.request(owner=wire.Owner(head.owner.pid, head.owner.start_time),
                            episode=head.episode, since=head.since, run=head.run), profile=head.profile)
                        fresh = replace(estimate, profile=replace(head.profile, estimated_at=fixture.clock.now()))
                        path = fixture.root / "assignment.json"
                        args = ["place-step", "--once", "--pid", str(head.owner.pid), "--episode", head.episode,
                                "--since", str(head.since), "--run", f"{head.run.pid}:{head.run.start_time}",
                                "--assignment-file", str(path), "--", *head.constraints.command]
                        with (fixture.serving(), mock.patch.object(client, "CLOCK", fixture.clock),
                              mock.patch.object(client, "step_request", side_effect=(estimate, fresh)) as estimate_step,
                              mock.patch("scripts.build_targets.build_targets.fixed_placement_constraints",
                                         return_value=head.constraints),
                              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO())):
                            self.assertEqual(client.main(args), 0, errors.getvalue())
                        self.assertEqual(estimate_step.call_count, 2)
                        local = client.read_assignment(path)
                    else:
                        local, = fixture.connect(head).replies()
                    assert isinstance(local, wire.LocalPlacementGranted)
                    self.assertEqual(local.assignment.since, head.since)
                    self.assertEqual(set(fixture.caller_reservations()), {head.episode})
                    continue

                if ending == "confirmed":
                    execution = execution_identity.ProcessExecution(remote.destination.host, "host-generation-a", 700001, "start")
                    key = fixture.server.host_evidence_key(head, remote.destination)
                    evidence = fixture.provider_evidence[key]
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    confirmed = replace(evidence, executions=((claim, execution_identity.ObservedExecution(execution)),))
                    fixture.provider_evidence[key] = confirmed
                    fixture.server.publish_host_evidence(confirmed)
                elif ending in ("time limit", "time limit with slot"):
                    fixture.clock.advance(hold_seconds - 1)
                    if ending == "time limit":
                        fixture.restart()
                    _ = fixture.run_pass()
                    self.assertEqual(fixture.caller_reservations(), {})
                    if slot_key:
                        self.assertIsInstance(fixture.server.slots[slot_key], records.ContinuationSlot)
                    fixture.clock.advance(1)
                else:
                    fixture.end_owner(wire.Owner(head.owner.pid, head.owner.start_time))
                _ = fixture.run_pass()
                if slot_key:
                    self.assertNotIn(slot_key, fixture.server.slots)
                self.assertEqual(set(fixture.caller_reservations()), {later.episode})
                self.assertNotIn(head.owner.pid, fixture.queue_pids())

    def test_a_row_behind_a_pending_mac_start_starts_in_the_room_left(self) -> None:
        # The head keeps its place and its need on natedev while its Mac start is pending (List 705).
        with PlacementFixture() as fixture:
            fixture.configure(remote_start_hold_seconds=600)
            head = placement_request(fixture, since=fixture.clock.now() - 60)
            head = replace(head, constraints=replace(head.constraints,
                candidates=(*head.constraints.candidates, local_candidate(fixture))))
            local_only = replace(head, constraints=replace(head.constraints, candidates=(local_candidate(fixture),)))
            _ = publish_candidate(fixture, head)
            remote = assignment_for(fixture, head)
            self.assertEqual(remote.destination.provider, "mac")

            later = local_cargo_request(fixture)
            started, = fixture.connect(later).replies()
            self.assertIsInstance(started, wire.LocalPlacementGranted)
            self.assertEqual(set(fixture.caller_reservations()), {later.episode})
            self.assertIn(head.owner.pid, fixture.queue_pids())

            # The Mac is busy, so the head returns to natedev. Its need was kept, so it starts at once.
            _ = publish_candidate(fixture, local_only)
            _ = publish_candidate(fixture, head, placement.TemporaryExclusion("busy"))
            refused, = fixture.connect(wire.ClaimFailure("mac-busy", remote, "busy")).replies()
            assert isinstance(refused, wire.DispatchStatus)
            self.assertEqual(refused.state, placement.ClosedAssignment("busy"))
            spaced, = fixture.connect(head).replies()
            assert isinstance(spaced, wire.PlacementWait) and isinstance(spaced.wait, wire.Wait)
            reason = spaced.wait.reason
            assert isinstance(reason, records.HeadAdmissionStatus)
            # Only the start spacing after the later row's start holds it; its room passes.
            assert isinstance(reason.cause, records.StartSpacingWait)
            self.assertTrue(reason.decision.room.passes)
            fixture.clock.advance(reason.cause.at - fixture.clock.now() + 1)
            local, = fixture.connect(head).replies()
            assert isinstance(local, wire.LocalPlacementGranted)
            self.assertEqual(local.assignment.since, head.since)
            self.assertEqual(set(fixture.caller_reservations()), {head.episode, later.episode})

    def test_ending_a_remote_start_releases_only_the_heads_claim(self) -> None:
        hold_seconds = 600
        deadline_cases = ("deadline with a newer slot", "deadline with no initial claim")
        for ending in (*deadline_cases, "lost local eligibility", "cancelled assignment"):
            with (self.subTest(ending=ending), PlacementFixture(private_child_starts=True) as fixture,
                  mock.patch.object(records, "process_start_time", side_effect=AssertionError("live start time read"))):
                _ = fixture.fixture_owner(os.getpid(), "1")
                fixture.configure(remote_start_hold_seconds=hold_seconds)
                run = fixture.run_owner()
                head = replace(placement_request(fixture, since=fixture.clock.now() - 60), run=run)
                head = replace(head, constraints=replace(head.constraints,
                    candidates=(*head.constraints.candidates, local_candidate(fixture))))
                later = (only_admitted(fixture.server.handle_request(fixture.request(run=run)))
                         if ending in deadline_cases else None)
                slot_key = ("" if ending == "deadline with no initial claim"
                            else fixture.finish_step(fixture.request(run=run)).reservation)
                _ = publish_candidate(fixture, head)
                remote = assignment_for(fixture, head)
                self.assertEqual(remote.destination.provider, "mac")
                self.assertIn(head.episode, fixture.server.waiters)
                claimed = fixture.server.slots.get(slot_key)
                if slot_key:
                    self.assertIsInstance(claimed, records.ContinuationSlot)
                else:
                    self.assertEqual(fixture.server.slots, {})

                if later is not None:
                    fixture.clock.advance(hold_seconds - 1)
                    fixture.release(later)
                    later_slot = fixture.server.slots[later.reservation]
                    if slot_key:
                        self.assertIsInstance(later_slot, records.BetweenStepsSlot)
                        self.assertIs(fixture.server.slots[slot_key], claimed)
                    else:
                        later_slot = gate.between_steps(later_slot)
                        _ = fixture.run_pass()
                    fixture.clock.advance(1)
                    _ = fixture.run_pass()
                    self.assertEqual(fixture.server.slots.get(later.reservation), later_slot)
                elif ending == "lost local eligibility":
                    retry = replace(head, local=wire.LocalAdmissionUnavailable("no local estimate"))
                    reply, = fixture.connect(retry).replies()
                    self.assertIsInstance(reply, wire.Assignment)
                else:
                    cancel = wire.CancelPlacement("cancel", head.episode, head.owner, "coordinator cancelled")
                    self.assertIsInstance(fixture.server.handle_request(cancel)[0], wire.Ok)
                    _ = fixture.run_pass()
                    self.assertNotIn(head.episode, fixture.server.current_assignments)

                self.assertNotIn(head.episode, fixture.server.waiters)
                if slot_key:
                    self.assertNotIn(slot_key, fixture.server.slots)

    def test_a_pending_mac_start_keeps_its_place_without_overriding_a_local_hold(self) -> None:
        with PlacementFixture() as fixture:
            head = placement_request(fixture, since=fixture.clock.now() - 60)
            local = replace(head, constraints=replace(head.constraints, candidates=(local_candidate(fixture),)))
            _ = publish_candidate(fixture, local, placement.TemporaryExclusion("blocked"))
            _ = publish_candidate(fixture, head)
            head = replace(head, constraints=replace(head.constraints,
                candidates=(*head.constraints.candidates, local_candidate(fixture))))
            _ = assignment_for(fixture, head)

            later = local_cargo_request(fixture)
            granted, = fixture.connect(later).replies()
            self.assertIsInstance(granted, wire.LocalPlacementGranted)
            self.assertEqual(set(fixture.caller_reservations()), {later.episode})

            _ = publish_candidate(fixture, local)
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [head.owner.pid])

    def test_a_pending_mac_only_start_does_not_hold_natedev(self) -> None:
        with PlacementFixture() as fixture:
            head = placement_request(fixture, since=fixture.clock.now() - 60)
            _ = publish_candidate(fixture, head)
            _ = assignment_for(fixture, head)

            later = local_cargo_request(fixture)
            granted, = fixture.connect(later).replies()
            self.assertIsInstance(granted, wire.LocalPlacementGranted)
            self.assertEqual(set(fixture.caller_reservations()), {later.episode})
            self.assertNotIn(head.owner.pid, fixture.queue_pids())

    def test_remote_refusal_gets_one_local_reservation_for_the_replacement(self) -> None:
        cases = ((offload.DeclinedMacRun("disk", 0), True, False),
                 (offload.NoTestMatchedOnMac(0), True, True), (offload.LostMacRun(0), True, True),
                 (offload.LostMacRun(0), False, False))
        for result, consumed, authorized in cases:
            with self.subTest(result=type(result).__name__, consumed=consumed), PlacementFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, constraints=replace(request.constraints,
                    candidates=(*request.constraints.candidates, local_candidate(fixture))))
                _ = publish_candidate(fixture, request)
                remote = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, remote)
                if consumed:
                    self.assertIsInstance(fixture.connect(consume_permission("remote-permission", remote, claim)).replies()[-1],
                                          wire.FirstAuthorization)
                _ = publish_candidate(fixture, request, placement.TemporaryExclusion("disk"))
                controller = offload.ProcessController()
                controller.attempt_evidence.provider = claim
                controller.attempt_evidence.cleanup = "confirmed"
                controller.attempt_evidence.launch_authorized = authorized
                adapter_request = offload.OffloadRequest(fixture.root, "hana", "call", offload.NO_RESULT_FILE, (),
                    owner="fixture-adapter", holder_session=claim_state.session_id(remote.session),
                    target=remote.destination.target, placement=offload.AssignedOffloadRequest(remote))
                with fixture.serving():
                    offload.report_placement_result(controller, adapter_request, result)
                fixture.clock.advance(0.01)
                _ = publish_candidate(fixture, request, placement.TemporaryExclusion("disk"))
                fixture.server.run_once(0)
                granted, = fixture.connect(request).replies()
                self.assertIsInstance(granted, wire.LocalPlacementGranted)
                if not isinstance(granted, wire.LocalPlacementGranted):
                    self.fail(f"A settled refusal did not permit local admission: {granted!r}")
                self.assertNotEqual(granted.assignment.attempt, remote.attempt)
                self.assertEqual((granted.assignment.episode, granted.assignment.since), (request.episode, request.since))
                self.assertEqual(set(fixture.server.reservations), {request.episode})
                self.assertEqual(fixture.connect(request).replies(), [granted])
                view, = fixture.connect(wire.ViewRequest()).replies()
                assert isinstance(view, wire.ViewReply)
                local = [row for row in view.reading.view.running if row.pid == request.owner.pid]
                self.assertEqual(len(local), 1)
                self.assertEqual(local[0].promise, 8 * GIB)
                self.assertEqual(fixture.connect(consume_permission("late-old-consumption", remote, claim)).replies()[0].__class__,
                                 wire.DispatchStatus)

    def test_remote_selection_releases_only_its_unused_continuation_without_spacing(self) -> None:
        with PlacementFixture() as fixture:
            leaving_run, staying_run = fixture.run_owner(), fixture.run_owner()
            leaving_key = fixture.finish_step(fixture.request(run=leaving_run)).reservation
            staying_key = fixture.finish_step(fixture.request(run=staying_run)).reservation
            self.assertIn(leaving_key, fixture.server.slots)
            retained = fixture.server.slots[staying_key]
            spacing = records.NextStartAt(fixture.clock.now() + 60)
            fixture.server.spacing = spacing
            request = replace(placement_request(fixture), run=leaving_run)
            _ = publish_candidate(fixture, request)
            assigned = assignment_for(fixture, request)
            self.assertEqual(assigned.destination.provider, "mac")
            self.assertNotIn(leaving_key, fixture.server.slots)
            self.assertEqual(fixture.server.slots[staying_key], retained)
            self.assertEqual(fixture.server.spacing, spacing)
            self.assertEqual(fixture.caller_reservations(), {})

    def test_terminal_reports_close_the_exact_attempt_and_cannot_close_its_replacement(self) -> None:
        cases = (("busy", 0, False, False, False), ("blocked", 0, False, False, False),
                 ("disk", 0, False, False, False), ("unreachable", 180, False, False, False),
                 ("disk", 0, True, False, False), ("disk", 0, False, True, False),
                 ("busy", 0, True, False, True), ("busy", 0, False, True, True),
                 ("unreachable", 180, False, False, True))
        for reason, delay, delayed_absence, stale_absence, foreign_claim in cases:
            with self.subTest(reason=reason, delayed_absence=delayed_absence,
                              stale_absence=stale_absence, foreign_claim=foreign_claim), PlacementFixture() as fixture:
                request = placement_request(fixture)
                _ = publish_candidate(fixture, request)
                original = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, original)
                if foreign_claim:
                    claim = replace(claim, claim_id="retained-claim", episode="previous-episode", attempt="previous-attempt")
                    retained = placement.AdoptedProviderClaim(claim, coordinator_holder(original), original.session,
                        original.destination.host, "host-generation-a")
                    _ = publish_candidate(fixture, request, claims=(retained,))
                else:
                    _ = fixture.connect(consume_permission("consume-original", original, claim)).replies()
                if not delayed_absence:
                    _ = publish_candidate(fixture, request)
                if stale_absence:
                    fixture.clock.advance(1)
                report = (wire.ClaimFailure("retained-claim-refused", original, reason, claim) if foreign_claim
                    else wire.ExecutionReport("prelaunch-refused", original, claim, execution_identity.ExecutionNotStarted(),
                        placement.PrelaunchRefused(reason), placement.DispatchPathSettled()))
                reported_at = fixture.clock.now()
                _ = fixture.connect(report).replies()
                if stale_absence:
                    closed = fixture.server.assignments[execution_identity.attempt_key(original.episode, original.attempt)]
                    self.assertIsInstance(closed.state, placement.ClosedAssignment)
                    self.assertEqual(closed.provider, claim)
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    fixture.clock.advance(1)
                    _ = publish_candidate(fixture, request)
                    _ = fixture.run_pass()
                if delayed_absence:
                    closed = fixture.server.assignments[execution_identity.attempt_key(original.episode, original.attempt)]
                    self.assertIsInstance(closed.state, placement.ClosedAssignment)
                    self.assertEqual(closed.provider, claim)
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    fixture.restart()
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    self.assertEqual(fixture.server.assignments[execution_identity.attempt_key(
                        original.episode, original.attempt)].provider, claim)
                    fixture.clock.advance(7)
                    _ = publish_candidate(fixture, request)
                    _ = fixture.run_pass()
                saved = fixture.server.assignments[execution_identity.attempt_key(original.episode, original.attempt)]
                self.assertIsInstance(saved.state, placement.ClosedAssignment)
                self.assertEqual(saved.retry, placement.RetryAt(reported_at + delay))
                places = dict(fixture.server.run_places)
                fixture.restart()
                if delay:
                    _ = publish_candidate(fixture, request)
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    fixture.clock.advance(delay - 0.01)
                    _ = publish_candidate(fixture, request)
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    fixture.clock.advance(0.01)
                elif reason == "busy" and fixture.clock.now() == reported_at:
                    _ = publish_candidate(fixture, request)
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    fixture.clock.advance(1)
                _ = publish_candidate(fixture, request)
                replacement = assignment_for(fixture, request)
                self.assertNotEqual(replacement.attempt, original.attempt)
                self.assertEqual(replacement.since, original.since)
                self.assertEqual(fixture.server.run_places, places)
                _ = fixture.connect(replace(report, request_id="late-old-report")).replies()
                self.assertEqual(assignment_for(fixture, request), replacement)
                replacement_claim = adopt_assignment(fixture, request, replacement)
                self.assertIsInstance(fixture.connect(consume_permission(
                    "replacement-launch", replacement, replacement_claim)).replies()[-1], wire.FirstAuthorization)

    def test_a_mac_linux_guest_that_took_no_run_returns_to_placement_without_a_delay(self) -> None:
        guest = placement.PlacementDestination("ssh", "mac-linux", "fixture-guest", FIXTURE_MAC_SCOPE)
        local = placement.PlacementDestination("local", "natedev", "natedev", FIXTURE_MAC_SCOPE)
        self.assertEqual(placement.retry_decision(guest, MAC_LINUX_NO_ANSWER, 10.0, 180), placement.RetryAt(10.0))
        self.assertEqual(placement.retry_decision(local, "busy", 10.0, 180), placement.RetryAt(10.0))

    def test_guest_placement_retries_failed_state_root_setup(self) -> None:
        with PlacementFixture() as fixture:
            root = fixture.root / ".local/state/build-targets"
            self.assertTrue(root.is_dir())
            sync_folder = atomic_file.sync_folder

            def fail_parent_sync(folder: Path) -> None:
                if folder == root.parent.parent:
                    raise OSError("fixture parent sync failed")
                sync_folder(folder)

            with mock.patch.object(atomic_file, "sync_folder", side_effect=fail_parent_sync) as sync:
                fixture.restart()
                request = mac_linux_and_natedev_request(fixture, natedev=False)
                _ = publish_candidate(fixture, request)
                refused, = fixture.server.handle_request(request)
                assert isinstance(refused, wire.DispatchStatus), refused
                reason = (f"Cannot prepare the Mac Linux state root {root}: fixture parent sync failed. "
                          + "Run build_targets.py setup-mac-linux on natedev.")
                self.assertEqual(refused.permission, placement.NoLaunchPermission(reason))
                self.assertEqual(refused.reason, reason)
                self.assertEqual(fixture.server.assignments, {})
                self.assertEqual(sync.call_args_list.count(mock.call(root.parent.parent)), 2)
                mixed = mac_linux_and_natedev_request(fixture)
                _ = publish_candidate(fixture, mixed)
                local, = fixture.server.handle_request(mixed)
                assert isinstance(local, wire.LocalPlacementGranted), local
                self.assertEqual(local.assignment.destination.target, "natedev")
                sync.side_effect = sync_folder
                guest = assignment_for(fixture, request)
                self.assertEqual(guest.destination.target, "mac-linux")
                self.assertEqual(sync.call_args_list.count(mock.call(root.parent.parent)), 4)

    def test_guest_state_root_failure_blocks_a_restored_launch_permission(self) -> None:
        with PlacementFixture() as fixture:
            root = fixture.root / ".local/state/build-targets"
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            sync_folder = atomic_file.sync_folder

            def fail_parent_sync(folder: Path) -> None:
                if folder == root.parent:
                    raise OSError("fixture parent sync failed")
                sync_folder(folder)

            with mock.patch.object(atomic_file, "sync_folder", side_effect=fail_parent_sync):
                fixture.restart()
                refused, = fixture.server.handle_request(request)
                assert isinstance(refused, wire.Refused), refused
                blocked, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
                assert isinstance(blocked, wire.DispatchStatus), blocked
                self.assertEqual(blocked.permission, placement.NoLaunchPermission(refused.reason))
            self.assertEqual(assignment_for(fixture, request), assignment)

    def test_a_guest_that_took_no_run_frees_the_run_for_natedev_at_once(self) -> None:
        # Two named machines with the real queue choice: the Mac Linux guest declines, natedev takes the run at once.
        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            declined = assignment_for(fixture, request)
            self.assertEqual(declined.destination.target, "mac-linux")
            status, = fixture.connect(wire.ClaimFailure("guest-took-no-run", declined, MAC_LINUX_NO_ANSWER)).replies()
            assert isinstance(status, wire.DispatchStatus)
            self.assertEqual(status.state, placement.ClosedAssignment(MAC_LINUX_NO_ANSWER))
            self.assertEqual(status.retry, placement.RetryAt(fixture.clock.now()))
            replacement, = fixture.server.handle_request(request)
            assert isinstance(replacement, wire.LocalPlacementGranted), replacement
            self.assertEqual(replacement.assignment.destination.target, "natedev")
            self.assertNotEqual(replacement.assignment.attempt, declined.attempt)

    def test_a_consumed_guest_assignment_stays_current_while_its_holder_lives(self) -> None:
        # The gate consumes the launch permission. The guest stays busy past the remote start hold
        # and after copies.py ends, until the gate ends.
        hold_seconds = 120
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        provider = mock.Mock(spec=["settlement"], settlement=settle)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "mac_linux_provider", return_value=provider),
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            fixture.configure(remote_start_hold_seconds=hold_seconds)
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            destination = assignment.destination
            self.assertEqual(destination.target, "mac-linux")
            gate_process = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, gate_process)
            self.assertIsInstance(granted, wire.FirstAuthorization)

            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)

            def passes(count: int) -> None:
                for _ in range(count):
                    fixture.clock.advance(60)
                    _ = publish_candidate(fixture, request)
                    _ = fixture.run_pass()

            passes(hold_seconds // 60 + 3)
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), key)
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            passes(2)
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), key)

            other = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, other)
            wait, = fixture.server.handle_request(other)
            assert isinstance(wait, wire.PlacementWait), wait
            self.assertEqual(wait.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            running, = (row for row in view.reading.view.running if row.assignment_target == "mac-linux")
            self.assertEqual(running.assignment_host, destination.host)

            fixture.end_owner(gate_process)
            passes(1)
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), key)
            fixture.restart()
            evidence_key = publish_candidate(fixture, request).key
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[evidence_key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), evidence_key)
            settle.assert_called_once_with(assignment.episode, int(assignment.attempt, 16), legacy_holder_ended=True)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), key)
            self.assertIsInstance(fixture.server.handle_request(other)[0], wire.PlacementWait)
            settle.return_value = placement.Settled()
            self.assertEqual(worker.probe_next(), evidence_key)
            _ = fixture.run_pass()
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)
            _ = publish_candidate(fixture, other)
            self.assertEqual(assignment_for(fixture, other).destination, destination)

    def test_a_guest_gate_that_took_no_run_after_its_consume_closes_for_a_retry(self) -> None:
        # The last system reading can still show the gate when copies.py reports the failure.
        for proof_required, start_pending in ((False, False), (False, True), (True, False)):
            settle = mock.Mock(return_value=placement.Pending("guest end unknown"))
            with (self.subTest(proof_required=proof_required, start_pending=start_pending),
                  PlacementFixture(private_child_starts=True) as fixture,
                  mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(settlement=settle)),
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                request = mac_linux_and_natedev_request(fixture)
                key = publish_candidate(fixture, request).key
                assignment = assignment_for(fixture, request)
                gate_process = guest_gate(fixture, assignment)
                granted, = consume_guest_permission(fixture, assignment, gate_process, proof_required=proof_required)
                assert isinstance(granted, wire.FirstAuthorization), granted
                claim = granted.claim
                pending = claim_state.pending_start_path(claim_state.state_paths(assignment.destination.target),
                    claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
                if start_pending:
                    pending.parent.mkdir(parents=True)
                    pending.touch()
                _ = fixture.run_pass()
                reading = fixture.server.system_evidence
                assert isinstance(reading, service.SystemEvidence)
                self.assertIn(gate_process.pid, reading.processes)

                live, = fixture.server.handle_request(wire.ClaimFailure("gate-live", assignment, MAC_LINUX_NO_ANSWER))
                assert isinstance(live, wire.DispatchStatus), live
                self.assertEqual(live.state, placement.CurrentAssignment())

                fixture.end_owner(gate_process)
                fixture.server.system_reader = FixedSystemReader(reading)
                settled, = fixture.server.handle_request(wire.ClaimFailure("gate-ended", assignment, MAC_LINUX_NO_ANSWER))
                assert isinstance(settled, wire.DispatchStatus), settled
                self.assertIsInstance(settled.permission, placement.PermissionConsumed)
                self.assertEqual(settled.retry, placement.RetryAt(fixture.clock.now()))
                if not proof_required and not start_pending:
                    self.assertEqual(settled.state, placement.ClosedAssignment(MAC_LINUX_NO_ANSWER))
                    self.assertNotIn(assignment.episode, fixture.server.current_assignments)
                    replacement, = fixture.server.handle_request(request)
                    assert isinstance(replacement, wire.LocalPlacementGranted), replacement
                    self.assertEqual(replacement.assignment.destination.target, "natedev")
                    self.assertNotEqual(replacement.assignment.attempt, assignment.attempt)
                    settle.assert_not_called()
                    continue

                self.assertEqual(settled.state, placement.CurrentAssignment())
                _ = fixture.run_pass()
                worker = fixture.server.host_readers[key].worker
                assert isinstance(worker, ManualEvidenceWorker)
                self.assertEqual(worker.probe_next(), key)
                settle.assert_called_once_with(assignment.episode, int(assignment.attempt, 16), legacy_holder_ended=False)
                _ = fixture.run_pass()
                self.assertIn(assignment.episode, fixture.server.current_assignments)
                settle.return_value = placement.Settled()
                self.assertEqual(worker.probe_next(), key)
                _ = fixture.run_pass()
                attempt_key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                if start_pending:
                    self.assertEqual(fixture.server.current_assignments.get(assignment.episode), attempt_key)
                    pending.unlink()
                    _ = fixture.run_pass()
                self.assertNotEqual(fixture.server.current_assignments.get(assignment.episode), attempt_key)
                saved = fixture.server.assignments[attempt_key]
                self.assertEqual(saved.state, placement.ClosedAssignment(MAC_LINUX_NO_ANSWER))

    def test_legacy_guest_no_run_stays_pending_when_registration_is_missing(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(granted, wire.FirstAuthorization), granted
            fixture.end_owner(holder)
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
            status, = fixture.server.handle_request(wire.ClaimFailure("gate-ended", assignment, MAC_LINUX_NO_ANSWER))
            assert isinstance(status, wire.DispatchStatus), status
            self.assertEqual(status.state, placement.CurrentAssignment())
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            report = fixture.server.assignments[key].terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertIsInstance(report.path, placement.DispatchPathPending)

            claim = granted.claim
            paths = claim_state.StatePaths(mac_linux_end_proof_journal().parent,
                                           "mac-linux", platform="linux")
            pending = claim_state.pending_start_path(paths,
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.touch()
            _ = fixture.run_pass()
            evidence_key = fixture.server.settlement_host_keys[key]
            worker = fixture.server.host_readers[evidence_key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), evidence_key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())

            write_guest_no_start_proof(fixture, claim)
            self.assertEqual(worker.probe_next(), evidence_key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
            pending.unlink()
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment(MAC_LINUX_NO_ANSWER))

    def test_guest_execution_outlives_holder_and_arbitrary_refusal_keeps_assignment(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(granted, wire.FirstAuthorization), granted
            observed = execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                assignment.destination.host, "guest-boot", 4321, "guest-start"))
            _ = fixture.server.handle_request(wire.ExecutionReport("running", assignment, granted.claim,
                observed, placement.AttemptRunning()))
            fixture.end_owner(holder)
            with mock.patch.object(fixture.server, "_start_pending", return_value=False):
                status, = fixture.server.handle_request(wire.ClaimFailure("lost-holder", assignment, "holder ended"))
                claimed_no_run, = fixture.server.handle_request(wire.ClaimFailure("no-run", assignment, MAC_LINUX_NO_ANSWER))
            assert isinstance(status, wire.DispatchStatus), status
            assert isinstance(claimed_no_run, wire.DispatchStatus), claimed_no_run
            self.assertEqual(status.state, placement.CurrentAssignment())
            self.assertEqual(claimed_no_run.state, placement.CurrentAssignment())
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)

    def test_observed_guest_survives_both_owners_until_settlement(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unknown"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(settlement=settle)),
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(granted, wire.FirstAuthorization), granted
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                assignment.destination.target, "guest-boot", "guest-machine", assignment.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("running", assignment, granted.claim, observed))
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            for restart in (False, True):
                if restart:
                    fixture.restart()
                with mock.patch.object(fixture.server, "_start_pending", return_value=False):
                    _ = publish_candidate(fixture, request)
                    _ = fixture.run_pass()
                self.assertIn(assignment.episode, fixture.server.current_assignments)

            settled = wire.ExecutionReport("ended", assignment, granted.claim, observed,
                placement.AttemptCompleted(0), placement.DispatchPathSettled())
            reply, = fixture.server.handle_request(settled)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.state, placement.CurrentAssignment())
            _ = fixture.run_pass()
            key = fixture.server.host_evidence_key(request, assignment.destination)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            settle.assert_called_once_with(assignment.episode, int(assignment.attempt, 16), legacy_holder_ended=True)
            _ = fixture.run_pass()
            self.assertIn(assignment.episode, fixture.server.current_assignments)
            settle.return_value = placement.Settled()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)
            saved = fixture.server.assignments[execution_identity.attempt_key(assignment.episode, assignment.attempt)]
            self.assertEqual(saved.state, placement.ClosedAssignment("completed"))

    def test_an_observed_legacy_guest_stays_pending_while_either_holder_lives(self) -> None:
        for holder_ends in (False, True):
            with self.subTest(holder_ends=holder_ends):
                self.check_observed_legacy_guest(holder_ends=holder_ends, owner_ends=not holder_ends)

    def test_an_observed_legacy_guest_settles_after_both_holders_end(self) -> None:
        self.check_observed_legacy_guest(holder_ends=True, owner_ends=True)

    def check_observed_legacy_guest(self, *, holder_ends: bool, owner_ends: bool) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch("scripts.aws_target.cloud_gate.start_reconcile_service") as submit):
            request = mac_linux_and_natedev_request(fixture)
            evidence_key = publish_candidate(fixture, request).key
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            granted, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(granted, wire.FirstAuthorization), granted
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                assignment.destination.target, "guest-boot", "guest-machine", assignment.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("running", assignment, granted.claim, observed))
            attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            self.assertTrue(fixture.server.assignments[attempt].guest_execution_observed)
            if holder_ends:
                fixture.end_owner(holder)
            if owner_ends:
                fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[evidence_key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), evidence_key)
            _ = fixture.run_pass()
            state = fixture.server.assignments[attempt].state
            if holder_ends and owner_ends:
                self.assertIsInstance(state, placement.ClosedAssignment)
                self.assertNotIn(assignment.episode, fixture.server.current_assignments)
            else:
                self.assertEqual(state, placement.CurrentAssignment())
                self.assertEqual(fixture.server.current_assignments.get(assignment.episode), attempt)
            submit.assert_not_called()

    def test_silent_guest_retries_after_the_guest_proves_no_start(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorized, wire.FirstAuthorization)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            self.assertIsInstance(fixture.server.assignments[attempt].terminal_report, placement.NoTerminalReport)

            claim = authorized.claim
            pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True)
            pending.touch()
            fixture.end_owner(holder)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            report = fixture.server.assignments[attempt].terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertEqual(report.outcome, admission_state.GUEST_SETTLEMENT_REQUESTED)
            self.assertEqual(report.received_at, fixture.clock.now())
            pending.unlink()
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertEqual(fixture.server.assignments[attempt].terminal_report, report)

            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)

            write_guest_no_start_proof(fixture, claim)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            replacement = assignment_for(fixture, request)
            self.assertEqual((replacement.episode, replacement.since), (guest.episode, guest.since))
            self.assertNotEqual(replacement.attempt, guest.attempt)
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)

    def test_silent_guest_holds_its_slot_while_a_start_is_pending(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorized, wire.FirstAuthorization)
            claim = authorized.claim
            pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True)
            pending.touch()
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            _ = fixture.run_pass()
            write_guest_no_start_proof(fixture, claim)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)

            pending.unlink()
            _ = fixture.run_pass()
            self.assertNotIn(guest.episode, fixture.server.current_assignments)

    def test_guest_settlement_request_waits_for_the_pending_start_to_clear(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorized, wire.FirstAuthorization)
            claim = authorized.claim
            pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True)
            pending.touch()
            fixture.end_owner(holder)
            self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(guest))[0], wire.Ok)
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            saved = fixture.server.assignments[attempt]
            report = saved.terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertEqual(report.outcome, admission_state.GUEST_SETTLEMENT_REQUESTED)
            self.assertIsInstance(report.path, placement.DispatchPathPending)

            write_guest_no_start_proof(fixture, claim)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.CurrentAssignment)

            pending.unlink()
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)

    def test_guest_exit_80_waits_for_exact_settlement(self) -> None:
        self.assert_guest_exit_80_retries_after_settlement(journal_unreadable=False)

    def test_guest_exit_80_retries_if_no_start_proof_becomes_unreadable(self) -> None:
        self.assert_guest_exit_80_retries_after_settlement(journal_unreadable=True)

    def assert_guest_exit_80_retries_after_settlement(self, *, journal_unreadable: bool) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        reconcile = mock.Mock()
        provider = mock.Mock(spec=["settlement", "reconcile_unproven"], settlement=settle, reconcile_unproven=reconcile)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "mac_linux_provider", create=True, return_value=provider),
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorization, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorization, wire.FirstAuthorization), authorization
            fixture.end_owner(holder)
            self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(guest))[0], wire.Ok)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            exact = (guest.episode, int(guest.attempt, 16))
            settle.assert_called_once_with(*exact, legacy_holder_ended=False)
            reconcile.assert_called_once_with(*exact)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            settle.return_value = placement.Settled()
            if journal_unreadable:
                mac_linux_end_proof_journal().mkdir(parents=True)
            self.assertEqual(worker.probe_next(), key)
            replacement, = fixture.server.handle_request(request)
            assert isinstance(replacement, wire.Assignment | wire.LocalPlacementGranted), replacement
            self.assertEqual((replacement.assignment.episode, replacement.assignment.since), (guest.episode, guest.since))
            self.assertNotEqual(replacement.assignment.attempt, guest.attempt)

    def test_zero_exit_inner_reset_requeues_at_original_rank_with_guest_slot_held(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(spec=["settlement"], settlement=settle))):
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            place_key, = fixture.server.places
            original_rank = fixture.server.places[place_key].move_id
            self.assertTrue(original_rank)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization)
            claim = authorized.claim
            paths = claim_state.StatePaths(mac_linux_end_proof_journal().parent, "mac-linux", platform="linux")
            pending = claim_state.pending_start_path(paths,
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.touch()
            failure = wire.ClaimFailure("zero-exit-inner-reset", guest, "mac_linux_start_unconfirmed")
            live, = fixture.server.handle_request(failure)
            assert isinstance(live, wire.DispatchStatus), live
            self.assertIsInstance(live.retry, placement.DoNotRetry)

            fixture.end_owner(holder)
            accepted, = fixture.server.handle_request(failure)
            assert isinstance(accepted, wire.DispatchStatus), accepted
            self.assertEqual(accepted.retry, placement.RetryAt(fixture.clock.now()))
            self.assertEqual(accepted.state, placement.CurrentAssignment())
            self.assertNotIn(request.episode, fixture.server.current_assignments)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS + 1)
            fixture.restart()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertNotIn(attempt, fixture.server.manual_guest_settlement)
            self.assertEqual(fixture.server.places[place_key].move_id, original_rank)
            self.assertEqual(fixture.server.handle_request(failure), [accepted])
            _ = publish_candidate(fixture, request)
            replacement, = fixture.server.handle_request(request)
            assert isinstance(replacement, wire.LocalPlacementGranted), replacement
            self.assertEqual(replacement.assignment.destination.target, "natedev")
            self.assertEqual(fixture.server.placement_eligibility[request.episode][0],
                placement.CandidateEligibility(guest.destination, placement.FixedExclusion(failure.reason)))
            self.assertEqual((replacement.assignment.episode, replacement.assignment.since), (guest.episode, guest.since))
            replacement_key = execution_identity.attempt_key(request.episode, replacement.assignment.attempt)
            self.assertNotEqual(replacement_key, attempt)

            other = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, other)
            wait, = fixture.server.handle_request(other)
            assert isinstance(wait, wire.PlacementWait), wait
            self.assertEqual(wait.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))

            key = fixture.server.settlement_host_keys[attempt]
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            settle.assert_called_once_with(guest.episode, int(guest.attempt, 16), legacy_holder_ended=False)
            settle.return_value = placement.Settled()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[attempt].state, placement.CurrentAssignment())
            pending.unlink()
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[attempt].state, placement.ClosedAssignment(failure.reason))
            self.assertEqual(fixture.server.current_assignments.get(request.episode), replacement_key)
            _ = publish_candidate(fixture, other)
            self.assertEqual(assignment_for(fixture, other).destination, guest.destination)

    def test_confirmed_guest_start_without_result_holds_slot_and_never_requeues(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(spec=["settlement"], settlement=settle))):
            request = mac_linux_and_natedev_request(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization)
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                "mac-linux", "guest-boot", "guest-machine", guest.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("started", guest, authorized.claim, observed))
            fixture.end_owner(holder)
            fixture.restart()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertIsInstance(fixture.server.assignments[attempt].confirmed_guest_start, records.ConfirmedGuestStart)
            failure = wire.ClaimFailure("unconfirmed", guest, "mac_linux_start_unconfirmed")
            refused, = fixture.server.handle_request(failure)
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertIsInstance(refused.retry, placement.DoNotRetry)
            self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(guest))[0], wire.Ok)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            self.assertEqual(fixture.server.current_assignments.get(request.episode), attempt)
            settle.return_value = placement.Settled()
            self.assertEqual(worker.probe_next(), key)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.state, placement.ClosedAssignment("cancelled"))
            self.assertIsInstance(reply.retry, placement.DoNotRetry)
            self.assertNotIn(request.episode, fixture.server.current_assignments)

    def test_guest_replacement_times_out_but_keeps_the_unsettled_slot(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(settlement=settle))):
            request = mac_linux_and_natedev_request(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            self.assertIsInstance(consume_guest_permission(fixture, guest, holder, proof_required=True)[0], wire.FirstAuthorization)
            fixture.end_owner(holder)
            failure = wire.ClaimFailure("gate-ended", guest, MAC_LINUX_NO_ANSWER)
            self.assertIsInstance(fixture.server.handle_request(failure)[0], wire.DispatchStatus)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS - 1)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            fixture.clock.advance(1)
            status, = fixture.server.handle_request(request)
            assert isinstance(status, wire.DispatchStatus), status
            self.assertEqual(status.assignment, guest)
            self.assertIsInstance(status.state, placement.CurrentAssignment)
            self.assertIn("Mac Linux did not confirm the end of attempt", status.reason)
            self.assertIn(str(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS), status.reason)
            self.assertIn(guest.attempt, status.reason)

            other = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, other)
            wait, = fixture.server.handle_request(other)
            assert isinstance(wait, wire.PlacementWait), wait
            self.assertEqual(wait.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))
            with_local = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, with_local)
            local, = fixture.server.handle_request(with_local)
            assert isinstance(local, wire.LocalPlacementGranted), local
            self.assertEqual(local.assignment.destination.target, "natedev")

            settle.return_value = placement.Settled()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            worker.expedite(key)
            self.assertEqual(worker.probe_next(), key)
            ended, = fixture.server.handle_request(request)
            assert isinstance(ended, wire.DispatchStatus), ended
            self.assertEqual(ended.state, placement.ClosedAssignment("cancelled"))
            self.assertEqual(ended.reason, status.reason)
            self.assertEqual(assignment_for(fixture, other).destination, guest.destination)

    def test_late_guest_proof_cannot_restart_a_replacement(self) -> None:
        for silent in (False, True):
            with (self.subTest(silent=silent), PlacementFixture(private_child_starts=True) as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
                  mock.patch.object(mac_linux, "reconcile_unproven")):
                request = mac_linux_and_natedev_request(fixture)
                key = publish_candidate(fixture, request).key
                guest = assignment_for(fixture, request)
                holder = guest_gate(fixture, guest)
                authorized, = consume_guest_permission(fixture, guest, holder, proof_required=not silent)
                assert isinstance(authorized, wire.FirstAuthorization)
                fixture.end_owner(holder)
                claim = authorized.claim
                pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                    claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
                if silent:
                    pending.parent.mkdir(parents=True)
                    pending.touch()
                else:
                    failure = wire.ClaimFailure("gate-ended", guest, MAC_LINUX_NO_ANSWER)
                    self.assertIsInstance(fixture.server.handle_request(failure)[0], wire.DispatchStatus)
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
                write_guest_no_start_proof(fixture, claim)
                pending.unlink(missing_ok=True)
                worker = fixture.server.host_readers[key].worker
                assert isinstance(worker, ManualEvidenceWorker)
                worker.expedite(key)
                self.assertEqual(worker.probe_next(), key)
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.DispatchStatus), reply
                self.assertEqual(reply.assignment, guest)
                self.assertIsInstance(reply.retry, placement.DoNotRetry)
                self.assertIn(guest.attempt, reply.reason)
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.DispatchStatus)
                self.assertNotIn(guest.episode, fixture.server.current_assignments)

    def test_unindexed_guest_replacement_expires_after_restart(self) -> None:
        send = mock.Mock(return_value=True)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(admission_alerts, "send_admission_alert", send),
              mock.patch.object(mac_linux, "reconcile_unproven") as reconcile):
            request = mac_linux_and_natedev_request(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(authorized, wire.FirstAuthorization)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            state = admission_state.read_state(fixture.state_dir)
            state.current_assignments[guest.episode] = "missing"
            _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))
            fixture.restart()
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            self.assertIn(attempt, fixture.server.manual_guest_settlement)
            fixture.end_owner(holder)

            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            started = fixture.clock.now()
            fixture.restart()
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS - 1)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            fixture.clock.advance(1)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.assignment, guest)
            self.assertIsInstance(reply.retry, placement.DoNotRetry)
            self.assertIn(guest.attempt, reply.reason)
            saved = admission_state.read_state(fixture.state_dir).assignments[attempt]
            self.assertIsInstance(saved.state, placement.CurrentAssignment)
            report = saved.terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertEqual(report.received_at, started)

            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            reconcile.assert_not_called()
            write_guest_no_start_proof(fixture, authorized.claim)
            self.assertEqual(worker.probe_next(), key)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.state, placement.ClosedAssignment("cancelled"))
            self.assertNotIn(guest.episode, fixture.server.current_assignments)

    def cancel_unindexed_guest_owner(
        self, fixture: PlacementFixture,
    ) -> tuple[placement.PlacementAssignment, placement.ProviderClaimReference, placement.HostEvidenceKey]:
        request = mac_linux_and_natedev_request(fixture, natedev=False)
        key = publish_candidate(fixture, request).key
        guest = assignment_for(fixture, request)
        holder = guest_gate(fixture, guest)
        authorized, = consume_guest_permission(fixture, guest, holder)
        assert isinstance(authorized, wire.FirstAuthorization)
        attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
        state = admission_state.read_state(fixture.state_dir)
        del state.current_assignments[guest.episode]
        _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))
        fixture.restart()
        self.assertIn(attempt, fixture.server.manual_guest_settlement)
        fixture.end_owner(holder)

        self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
        fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
        timed_out, = fixture.server.handle_request(request)
        assert isinstance(timed_out, wire.DispatchStatus), timed_out
        self.assertEqual(timed_out.assignment, guest)
        self.assertIsInstance(timed_out.retry, placement.DoNotRetry)
        cancel = wire.CancelPlacement("cancel", request.episode, request.owner, timed_out.reason)
        self.assertEqual(fixture.server.handle_request(cancel), [wire.Ok()])

        return guest, authorized.claim, key

    def test_reused_episode_waits_for_another_coordinators_guest_settlement(self) -> None:
        for proof_late in (False, True):
            with (self.subTest(proof_late=proof_late), PlacementFixture(private_child_starts=True) as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
                  mock.patch.object(admission_alerts, "send_admission_alert", return_value=True)):
                guest, claim, key = self.cancel_unindexed_guest_owner(fixture)
                attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
                new_request = replace(mac_linux_and_natedev_request(fixture, natedev=False), episode=guest.episode)
                wait, = fixture.server.handle_request(new_request)
                assert isinstance(wait, wire.PlacementWait), wait
                self.assertEqual(wait.since, new_request.since)
                self.assertEqual(fixture.server.assignments[attempt].state, placement.CurrentAssignment())

                limit = memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS
                fixture.clock.advance(limit if proof_late else limit - 2)
                write_guest_no_start_proof(fixture, claim)
                worker = fixture.server.host_readers[key].worker
                assert isinstance(worker, ManualEvidenceWorker)
                self.assertEqual(worker.probe_next(), key)
                fixture.clock.advance(1)
                _ = fixture.run_pass()
                _ = publish_candidate(fixture, new_request)
                self.assertEqual(fixture.server.assignments[attempt].state, placement.ClosedAssignment("cancelled"))
                if proof_late:
                    reply, = fixture.server.handle_request(new_request)
                    assert isinstance(reply, wire.DispatchStatus), reply
                    self.assertEqual(reply.retry, placement.DoNotRetry(reply.reason))
                    self.assertNotIn(new_request.episode, fixture.server.current_assignments)
                    fixture.restart()
                    self.assertEqual(fixture.server.handle_request(new_request), [reply])
                else:
                    replacement = assignment_for(fixture, new_request)
                    self.assertEqual(replacement.owner, new_request.owner)
                    self.assertNotEqual(replacement.attempt, guest.attempt)

    def test_reused_episode_times_out_when_a_proved_guest_still_has_a_pending_start(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(admission_alerts, "send_admission_alert", return_value=True)):
            guest, claim, key = self.cancel_unindexed_guest_owner(fixture)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True)
            pending.touch()
            request = replace(mac_linux_and_natedev_request(fixture, natedev=False), episode=guest.episode)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)

            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS - 1)
            write_guest_no_start_proof(fixture, claim)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)

            fixture.clock.advance(1)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.assignment, placement.UnknownAssignment(guest.episode, ""))
            self.assertEqual(reply.retry, placement.DoNotRetry(reply.reason))
            self.assertIn(guest.attempt, reply.reason)
            saved = fixture.server.assignments[attempt]
            self.assertIsInstance(saved.state, placement.CurrentAssignment)
            self.assertIsInstance(saved.permission, placement.PermissionConsumed)
            self.assertTrue(pending.exists())

            other = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, other)
            wait, = fixture.server.handle_request(other)
            assert isinstance(wait, wire.PlacementWait), wait
            self.assertEqual(wait.eligibility[0].eligibility, placement.TemporaryExclusion("busy"))

            pending.unlink()
            self.assertEqual(fixture.server.handle_request(request), [reply])
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)
            self.assertEqual(assignment_for(fixture, other).destination, guest.destination)

    def test_reused_episode_times_out_when_the_first_marker_clear_check_is_late(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(admission_alerts, "send_admission_alert", return_value=True)):
            guest, claim, key = self.cancel_unindexed_guest_owner(fixture)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            pending = claim_state.pending_start_path(claim_state.state_paths(guest.destination.target),
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True)
            pending.touch()
            request = replace(mac_linux_and_natedev_request(fixture, natedev=False), episode=guest.episode)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)

            limit = memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS
            fixture.clock.advance(limit - 1)
            write_guest_no_start_proof(fixture, claim)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)

            fixture.clock.advance(2)
            pending.unlink()
            _ = fixture.run_pass()
            _ = publish_candidate(fixture, request)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.assignment, placement.UnknownAssignment(guest.episode, ""))
            self.assertEqual(reply.retry, placement.DoNotRetry(reply.reason))
            self.assertIn(guest.attempt, reply.reason)
            self.assertEqual(fixture.server.assignments[attempt].state, placement.ClosedAssignment("cancelled"))
            self.assertNotIn(guest.episode, fixture.server.current_assignments)

    def test_reused_episode_expires_at_its_own_deadline_after_restart(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(admission_alerts, "send_admission_alert", return_value=True)):
            guest, _, _ = self.cancel_unindexed_guest_owner(fixture)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            new_request = replace(mac_linux_and_natedev_request(fixture, natedev=False), episode=guest.episode)
            limit = memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS
            fixture.clock.advance(5)
            self.assertIsInstance(fixture.server.handle_request(new_request)[0], wire.PlacementWait)
            state = admission_state.read_state(fixture.state_dir)
            snapshot = cast(dict[str, object], json.loads((fixture.state_dir / "state.json").read_text()))
            self.assertNotIn("guest_settlement_waits", snapshot)
            self.assertEqual(state.placement_requests[guest.episode].since, new_request.since)
            fixture.restart()
            fixture.clock.advance(limit - 6)
            self.assertIsInstance(fixture.server.handle_request(new_request)[0], wire.PlacementWait)
            original = fixture.server.assignments[attempt]
            fixture.clock.advance(1)
            timed_out, = fixture.server.handle_request(new_request)
            assert isinstance(timed_out, wire.DispatchStatus), timed_out
            self.assertEqual(timed_out.assignment, placement.UnknownAssignment(guest.episode, ""))
            self.assertEqual(timed_out.retry, placement.DoNotRetry(timed_out.reason))
            self.assertIn(guest.attempt, timed_out.reason)
            self.assertIn(f"within {limit} seconds", timed_out.reason)
            self.assertEqual(fixture.server.assignments[attempt], original)
            self.assertEqual(original.state, placement.CurrentAssignment())

            cancel = wire.CancelPlacement("cancel-new", new_request.episode, new_request.owner, timed_out.reason)
            self.assertEqual(fixture.server.handle_request(cancel), [wire.Ok()])
            next_request = replace(mac_linux_and_natedev_request(fixture, natedev=False), episode=guest.episode)
            self.assertIsInstance(fixture.server.handle_request(next_request)[0], wire.PlacementWait)
            self.assertEqual(fixture.server.assignments[attempt], original)

    def test_guest_in_a_different_state_dir_waits_for_proof_after_both_holders_exit(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.dict(os.environ),
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            _ = os.environ.pop("BUILD_TARGETS_STATE_DIR", None)
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            claim_id = mac_test.MAC_LINUX_CLAIM_ID_PREFIX + "fixture"
            claim = placement.ProviderClaimReference(guest.destination.provider, guest.destination.target,
                guest.destination.scope, claim_id, guest.episode, guest.attempt)
            guest_claim = claim_state.ClaimIdentity(claim_id, guest.episode, guest.attempt)
            settings = mac_linux.GuestSettings(("fixture-mac", "fixture-guest"), "guest", 1, 10, 20, connect_attempt_limit=3)
            checkout = mac_linux.GuestCheckoutIdentity("guest-machine", "/fixture")
            source = mac_linux.CandidateSource("head", "commit", "tree", "main", "origin", "runner",
                                               frozenset({"module"}), ModuleCoverage.COMPLETE)
            armed = mac_linux.ArmedGuestAttempt("guest-run", checkout.machine_id, "guest-boot", 10,
                                                settings.guest_user, checkout.checkout)
            service_journal = mac_linux_end_proof_journal()
            gate_state = fixture.root / "gate-state"
            gate_state.mkdir()

            def consume(message: wire.ConsumePermission) -> wire.FirstAuthorization:
                legacy = replace(message, guest_proof_required=False)
                envelope = cast(dict[str, dict[str, object]], json.loads(wire.encode_request(legacy)))
                self.assertNotIn("guest_proof_required", envelope["data"])
                decoded = wire.parse_request(wire.encode_request(message))
                self.assertEqual(decoded, message)
                gate_journal = mac_linux_end_proof_journal()
                self.assertNotEqual(gate_journal, service_journal)
                self.assertTrue(gate_journal.is_file())
                self.assertFalse(service_journal.exists())
                reply, = fixture.server.handle_request(decoded)
                assert isinstance(reply, wire.FirstAuthorization), reply
                self.assertIsInstance(fixture.server.handle_request(legacy)[0], wire.DispatchStatus)
                return reply

            with (mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(gate_state)}),
                  mock.patch.object(mac_linux, "new_run_settings", return_value=settings),
                  mock.patch.object(mac_linux, "candidate_source", return_value=source),
                  mock.patch.object(cloud_gate_run, "accepts_suite_mode", return_value=True),
                  mock.patch.object(mac_linux, "read_guest_checkout", return_value=checkout),
                  mock.patch.object(mac_linux, "mac_linux_reservation", return_value=nullcontext(guest_claim)),
                  mock.patch.object(mac_linux, "transfer_source",
                                    side_effect=mac_linux.GuestEndUnproven("guest still running", armed)),
                  mock.patch.object(os, "getpid", return_value=holder.pid),
                  mock.patch.object(process_start, "process_start", return_value=process_start.Started(holder.start_time)),
                  mock.patch.object(store, "host_name", return_value=guest.owner.host),
                  mock.patch.object(mac_run, "claim_held", return_value=True),
                  mock.patch.object(client, "consume_permission", side_effect=consume),
                  self.assertRaisesRegex(mac_linux.GuestEndUnproven, "guest still running")):
                _ = mac_linux.route(fixture.root, mode=SuiteMode.GATE, full=True, module_time_limit_s=3,
                                    selected=ALL_MODULES, record=RecordSelection("full"),
                                    gate_job=StepJob("test-all", unit="fixture"), assignment=guest)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            fixture.restart()
            saved = fixture.server.assignments[attempt]
            self.assertTrue(saved.guest_proof_required)
            self.assertFalse(saved.guest_execution_observed)
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                guest.destination.target, "guest-boot", "guest-machine", guest.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("started", guest, claim, observed))
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            fixture.restart()

            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            saved = fixture.server.assignments[attempt]
            self.assertIsInstance(saved.state, placement.CurrentAssignment)
            self.assertTrue(saved.guest_proof_required)
            write_guest_no_start_proof(fixture, claim)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)

    def test_worker_recovers_a_lost_guest_end_report_after_restart(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest still running"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "mac_linux_provider", create=True, return_value=object()) as provider,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            granted, = consume_guest_permission(fixture, guest, holder)
            assert isinstance(granted, wire.FirstAuthorization)
            observed = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                guest.destination.target, "guest-boot", "guest-machine", guest.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("running", guest, granted.claim, observed))
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            fixture.restart()
            key = publish_candidate(fixture, request).key
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            provider.assert_called_once()
            _ = fixture.run_pass()
            self.assertIn(guest.episode, fixture.server.current_assignments)
            provider.return_value = mock.Mock(spec=["settlement"], settlement=settle)
            self.assertEqual(worker.probe_next(), key)
            settle.assert_called_once_with(guest.episode, int(guest.attempt, 16), legacy_holder_ended=True)
            _ = fixture.run_pass()
            self.assertIn(guest.episode, fixture.server.current_assignments)
            settle.return_value = placement.Settled()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            saved = fixture.server.assignments[execution_identity.attempt_key(guest.episode, guest.attempt)]
            self.assertIsInstance(saved.state, placement.ClosedAssignment)
            terminal = saved.terminal_report
            assert isinstance(terminal, placement.TerminalAttemptReport)
            self.assertIsInstance(terminal.path, placement.DispatchPathSettled)

    def test_a_guest_attempt_stays_current_after_its_gate_ends_while_its_owner_lives(self) -> None:
        # The coordinator can report a decline after the gate ends.
        settle = mock.Mock(return_value=placement.Settled())
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(settlement=settle)),
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            def ended_gate(*, proof_required: bool = False) -> tuple[wire.PlacementRequest, placement.PlacementAssignment]:
                request = mac_linux_and_natedev_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                gate_process = guest_gate(fixture, assignment)
                granted, = consume_guest_permission(fixture, assignment, gate_process, proof_required=proof_required)
                self.assertIsInstance(granted, wire.FirstAuthorization)
                fixture.end_owner(gate_process)
                fixture.clock.advance(60)
                _ = publish_candidate(fixture, request)
                _ = fixture.run_pass()
                self.assertEqual(fixture.server.current_assignments.get(assignment.episode),
                                 execution_identity.attempt_key(assignment.episode, assignment.attempt))
                return request, assignment

            report_request, reported = ended_gate(proof_required=True)
            settled, = fixture.server.handle_request(wire.ClaimFailure("gate-ended", reported, MAC_LINUX_NO_ANSWER))
            assert isinstance(settled, wire.DispatchStatus), settled
            self.assertEqual(settled.state, placement.CurrentAssignment())
            self.assertEqual(settled.retry, placement.RetryAt(fixture.clock.now()))
            _ = fixture.run_pass()
            key = fixture.server.host_evidence_key(report_request, reported.destination)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            settle.assert_called_once_with(reported.episode, int(reported.attempt, 16), legacy_holder_ended=False)
            _ = fixture.run_pass()
            self.assertNotEqual(fixture.server.current_assignments.get(reported.episode),
                execution_identity.attempt_key(reported.episode, reported.attempt))
            settle.reset_mock()

            request, silent = ended_gate()
            fixture.end_owner(wire.Owner(request.owner.pid, request.owner.start_time))
            _ = fixture.run_pass()
            self.assertIn(silent.episode, fixture.server.current_assignments)
            key = fixture.server.host_evidence_key(request, silent.destination)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            settle.assert_called_once_with(silent.episode, int(silent.attempt, 16), legacy_holder_ended=True)
            _ = fixture.run_pass()
            self.assertNotIn(silent.episode, fixture.server.current_assignments)

    def test_a_gate_newer_than_the_system_reading_consumes_its_guest_permission(self) -> None:
        # copies.py starts the gate after the last system reading, so that reading does not show the holder.
        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            reading = fixture.server.system_evidence
            assert isinstance(reading, service.SystemEvidence)
            fixture.server.system_reader = FixedSystemReader(reading)
            gate_process = guest_gate(fixture, assignment)
            self.assertNotIn(gate_process.pid, reading.processes)
            granted, = consume_guest_permission(fixture, assignment, gate_process)
            self.assertIsInstance(granted, wire.FirstAuthorization)

    def test_a_gate_whose_pid_named_another_process_in_the_reading_consumes_its_guest_permission(self) -> None:
        # The last system reading shows the gate pid with the start time of an earlier process.
        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            gate_process = guest_gate(fixture, assignment)
            write_process(fixture.proc.path, gate_process.pid, parent=1, start="earlier-process")
            _ = fixture.run_pass()
            reading = fixture.server.system_evidence
            assert isinstance(reading, service.SystemEvidence)
            self.assertEqual(reading.processes[gate_process.pid].start, "earlier-process")
            write_process(fixture.proc.path, gate_process.pid, parent=assignment.owner.pid, start=gate_process.start_time)
            fixture.server.system_reader = FixedSystemReader(reading)
            granted, = consume_guest_permission(fixture, assignment, gate_process)
            self.assertIsInstance(granted, wire.FirstAuthorization)

    def test_a_holder_the_fresh_read_does_not_confirm_keeps_the_guest_permission(self) -> None:
        # The last system reading shows the holder pid with the start time of an earlier process.
        # The fresh read then refuses a holder that is not a descendant or that states a start that is not live.
        cases = (("not a descendant", False, None), ("not the live start", True, "not-the-live-start"))
        for case, descendant, stated_start in cases:
            with self.subTest(case), PlacementFixture() as fixture:
                request = mac_linux_and_natedev_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                gate_process = guest_gate(fixture, assignment)
                write_process(fixture.proc.path, gate_process.pid, parent=1, start="earlier-process")
                _ = fixture.run_pass()
                reading = fixture.server.system_evidence
                assert isinstance(reading, service.SystemEvidence)
                self.assertEqual(reading.processes[gate_process.pid].start, "earlier-process")
                parent = assignment.owner.pid if descendant else 1
                write_process(fixture.proc.path, gate_process.pid, parent=parent, start=gate_process.start_time)
                fixture.server.system_reader = FixedSystemReader(reading)
                holder = wire.Owner(gate_process.pid, stated_start or gate_process.start_time)
                refused, = consume_guest_permission(fixture, assignment, holder)
                assert isinstance(refused, wire.DispatchStatus), refused
                self.assertEqual(refused.reason, "claim holder is not a live coordinator descendant")
                self.assertEqual(refused.state, placement.CurrentAssignment())
                self.assertEqual(refused.permission, placement.PermissionAvailable())

    def test_a_guest_consume_without_the_held_claim_keeps_the_permission(self) -> None:
        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            refused, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment), held=False)
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertEqual(refused.reason, "the exact claim is not adopted")
            self.assertEqual(refused.state, placement.CurrentAssignment())
            self.assertEqual(refused.permission, placement.PermissionAvailable())

    def test_a_guest_consume_with_unreadable_claim_state_keeps_the_permission(self) -> None:
        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            unreadable = claim_state.ClaimStateUnreadable(fixture.root / "claims", OSError("fixture read error"))
            refused, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment), held=unreadable)
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertEqual(refused.reason, f"adoption evidence is unavailable: {unreadable}")
            self.assertEqual(refused.state, placement.CurrentAssignment())
            self.assertEqual(refused.permission, placement.PermissionAvailable())

    def test_mac_linux_declines_wait_for_a_new_available_reading(self) -> None:
        with PlacementFixture(private_child_starts=True) as fixture:
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            attempts: set[str] = set()
            for decline in range(3):
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                attempts.add(assignment.attempt)
                failure = wire.ClaimFailure(f"decline-{decline}", assignment, MAC_LINUX_NO_ANSWER)
                status, = fixture.server.handle_request(failure)
                assert isinstance(status, wire.DispatchStatus), status
                self.assertEqual(status.state, placement.ClosedAssignment(MAC_LINUX_NO_ANSWER))
                self.assertEqual(status.retry, placement.RetryAt(fixture.clock.now()))
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            replacement = assignment_for(fixture, request)
            self.assertNotIn(replacement.attempt, attempts)
            self.assertEqual(replacement.episode, request.episode)

    def test_a_guest_probe_that_read_a_decline_keeps_a_newer_available_reading(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
            _ = fixture.server.handle_request(request)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            declined = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            fixture.clock.advance(1)
            newer: list[placement.HostEvidence] = []

            def read_decline_then_publish(_key: placement.HostEvidenceKey) -> placement.HostEvidence:
                # A slow probe read the decline; a newer reading arrives before the probe ends.
                newer.append(publish_candidate(fixture, request))
                return declined

            fixture.server.host_probe = read_decline_then_publish
            self.assertEqual(worker.probe_next(), key)
            self.assertEqual(worker.evidence(key), newer[0])

    def test_settings_refusals_retry_after_the_provider_settings_change(self) -> None:
        for reason in ("off", "repo", "command"):
            with self.subTest(reason=reason), PlacementFixture() as fixture:
                settings = fixture.root / "provider.conf"
                _ = write_config_fixture(settings, template="mac_test")
                request = placement_request(fixture)
                candidate = replace(request.constraints.candidates[0],
                    settings=placement.ExplicitProviderSettings(settings))
                request = replace(request, constraints=replace(request.constraints, candidates=(candidate,)))
                original_evidence = publish_candidate(fixture, request)
                assigned = assignment_for(fixture, request)
                if reason == "repo":
                    claim = adopt_assignment(fixture, request, assigned)
                    _ = fixture.server.handle_request(wire.ExecutionReport("settings-refused", assigned,
                        claim, execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused(reason),
                        placement.DispatchPathSettled()))
                else:
                    _ = fixture.server.handle_request(wire.ClaimFailure("settings-refused", assigned, reason))
                fixture.restart()
                _ = publish_candidate(fixture, request)
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.DispatchStatus)
                self.assertEqual(reply.retry, placement.DoNotRetry(reason))

                _ = write_config_fixture(settings, "probe_timeout_s=16\n", template="mac_test")
                fixture.clock.advance(1)
                current_evidence = publish_candidate(fixture, request)
                self.assertNotEqual(original_evidence.key.configuration_generation,
                                    current_evidence.key.configuration_generation)
                with mock.patch.object(fixture.server, "host_evidence_key",
                                       wraps=fixture.server.host_evidence_key) as read_key:
                    _ = fixture.run_pass()
                saved_request = replace(request, identity=replace(request.identity, item=records.MISSING_ITEM))
                read_key.assert_called_once_with(saved_request, assigned.destination)
                if reason == "command":
                    self.assertNotIn(assigned.episode, fixture.server.current_assignments)
                    self.assertEqual(fixture.server.placement_eligibility[assigned.episode],
                        (placement.CandidateEligibility(assigned.destination, placement.FixedExclusion(reason)),))
                else:
                    key = fixture.server.current_assignments.get(assigned.episode)
                    self.assertIsNotNone(key, "the next pass must assign the target")
                    assert key is not None
                    renewed = fixture.server.assignments[key].assignment
                    self.assertNotEqual(renewed.attempt, assigned.attempt)
                    self.assertEqual((renewed.destination, renewed.since), (assigned.destination, assigned.since))
                    repeated, = fixture.server.handle_request(request)
                    assert isinstance(repeated, wire.Assignment)
                    self.assertEqual(repeated.assignment, renewed)

    def test_an_older_settings_refusal_without_a_generation_can_retry(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assigned = assignment_for(fixture, request)
            _ = fixture.server.handle_request(wire.ClaimFailure("old-off-refusal", assigned, "off"))
            key = execution_identity.attempt_key(assigned.episode, assigned.attempt)
            path = fixture.state_dir / "state.json"
            state = cast(dict[str, object], json.loads(path.read_text()))
            assignments = cast(dict[str, dict[str, object]], state["assignments"])
            _ = assignments[key].pop("assigned_settings_generation")
            _ = assignments[key].pop("refusal_settings")
            assignments[key]["settings_refusal_generation"] = {"kind": "SettingsRefusalGeneration", "digest": "old"}
            _ = path.write_text(json.dumps(state))
            fixture.restart()
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("off"))
            _ = publish_candidate(fixture, request)
            _ = fixture.run_pass()
            self.assertIn(assigned.episode, fixture.server.current_assignments)
            self.assertNotEqual(fixture.server.current_assignments[assigned.episode], key)

    def test_enabling_the_route_before_the_refusal_report_permits_a_retry(self) -> None:
        with PlacementFixture() as fixture:
            settings = fixture.root / "provider.conf"
            _ = write_config_fixture(settings, template="mac_test")
            registry = fixture.root / "build_targets.conf"
            request = placement_request(fixture)
            candidate = replace(request.constraints.candidates[0], settings=placement.ExplicitProviderSettings(settings))
            request = replace(request, constraints=replace(request.constraints, candidates=(candidate,)))
            _ = publish_candidate(fixture, request)
            assigned = assignment_for(fixture, request)
            _ = write_config_fixture(registry, "enabled.mac=off\n")
            disabled = fixture.server.host_evidence_key(request, assigned.destination)
            fixture.restart()
            _ = write_config_fixture(registry, "enabled.mac=on\n")
            self.assertIsInstance(fixture.server.handle_request(
                wire.ClaimFailure("delayed-off-refusal", assigned, "off",
                                  refusal_settings=records.RefusalSettings(disabled.configuration_generation)))[0],
                wire.DispatchStatus)
            enabled = publish_candidate(fixture, request)
            self.assertNotEqual(disabled.configuration_generation, enabled.key.configuration_generation)
            with mock.patch.object(offload, "refresh_cargo_berth", return_value=""):
                with mock.patch.object(threading.Thread, "start", autospec=True):
                    fixture.server._start_mac_berth_install(  # pyright: ignore[reportPrivateUsage]
                        eligibility.probe_settings(conf.read(settings)), claude_head="fixture")
                    installing = fixture.server.mac_berth_install
                    assert installing is not None
                installing.thread.run()
            _ = fixture.run_pass()
            key = fixture.server.current_assignments.get(assigned.episode)
            self.assertIsNotNone(key, "the first pass with the enabled settings must assign the target")
            assert key is not None
            renewed = fixture.server.assignments[key].assignment
            self.assertNotEqual(renewed.attempt, assigned.attempt)
            self.assertEqual((renewed.destination, renewed.since), (assigned.destination, assigned.since))

    def test_settled_repo_decline_waits_for_a_settings_change(self) -> None:
        with PlacementFixture() as fixture:
            settings = fixture.root / "provider.conf"
            _ = write_config_fixture(settings, template="mac_test")
            request = placement_request(fixture)
            candidate = replace(request.constraints.candidates[0], settings=placement.ExplicitProviderSettings(settings))
            request = replace(request, constraints=replace(request.constraints, candidates=(candidate,)))
            _ = publish_candidate(fixture, request)
            assigned = assignment_for(fixture, request)
            claim = adopt_assignment(fixture, request, assigned)
            self.assertEqual(fixture.server.handle_request(consume_permission("repo-consume", assigned, claim)),
                [wire.FirstAuthorization(assigned, claim, item=records.MISSING_ITEM)])
            _ = fixture.connect(wire.ExecutionReport("repo-decline", assigned, claim, execution_identity.ExecutionNotStarted(),
                placement.AttemptDeclined("repo"), placement.DispatchPathSettled())).replies()
            key = execution_identity.attempt_key(assigned.episode, assigned.attempt)
            for pass_number in range(3):
                with self.subTest(pass_number=pass_number):
                    fixture.clock.advance(1)
                    _ = publish_candidate(fixture, request)
                    _ = fixture.run_pass()
                    self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("repo"))
                    self.assertEqual(fixture.server.assignments[key].retry, placement.DoNotRetry("repo"))
                    self.assertNotIn(assigned.episode, fixture.server.current_assignments)
                if pass_number == 0:
                    fixture.restart()
            _ = write_config_fixture(settings, "linux_only.hana=\n", template="mac_test")
            _ = publish_candidate(fixture, request)
            _ = fixture.run_pass()
            replacement = assignment_for(fixture, request)
            self.assertNotEqual(replacement.attempt, assigned.attempt)
            self.assertEqual((replacement.destination, replacement.since), (assigned.destination, assigned.since))

    def test_a_settings_read_error_does_not_interrupt_a_refusal_report(self) -> None:
        with PlacementFixture() as fixture:
            settings = fixture.root / "provider.conf"
            _ = write_config_fixture(settings, template="mac_test")
            request = placement_request(fixture)
            candidate = replace(request.constraints.candidates[0], settings=placement.ExplicitProviderSettings(settings))
            request = replace(request, constraints=replace(request.constraints, candidates=(candidate,)))
            _ = publish_candidate(fixture, request)
            assigned = assignment_for(fixture, request)
            read_bytes = conf.read_bytes

            def read(path: Path) -> conf.ConfigurationBytes:
                if path == settings:
                    raise PermissionError("private provider settings are unreadable")
                return read_bytes(path)

            with mock.patch.object(conf, "read_bytes", new=read):
                reply, = fixture.connect(wire.ClaimFailure("unreadable-provider", assigned, "off")).replies()
                self.assertIsInstance(reply, wire.DispatchStatus)
                self.assertIsInstance(fixture.connect(wire.ViewRequest()).replies()[0], wire.ViewReply)
                denied, = fixture.server.handle_request(request)
                self.assertIsInstance(denied, wire.PlacementWait)
            key = execution_identity.attempt_key(assigned.episode, assigned.attempt)
            saved = admission_state.read_state(fixture.state_dir).assignments[key]
            self.assertEqual(saved.state, placement.ClosedAssignment("off"))
            self.assertIsInstance(saved.terminal_report, placement.TerminalAttemptReport)
            assert isinstance(saved.terminal_report, placement.TerminalAttemptReport)
            self.assertEqual(saved.terminal_report.outcome, placement.PrelaunchRefused("off"))

    def test_final_command_results_never_retry_on_another_available_host(self) -> None:
        for status in (0, 17):
            with self.subTest(status=status), PlacementFixture() as fixture:
                request = placement_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                _ = fixture.connect(consume_permission("consume-completed", assignment, claim)).replies()
                _ = publish_candidate(fixture, request)
                _ = fixture.connect(wire.ExecutionReport("completed", assignment, claim,
                    execution_identity.ExecutionNotStarted(), placement.AttemptCompleted(status),
                    placement.DispatchPathSettled())).replies()
                fixture.restart()
                reply, = fixture.connect(request).replies()
                self.assertIsInstance(reply, wire.DispatchStatus)
                assert isinstance(reply, wire.DispatchStatus)
                self.assertIsInstance(reply.state, placement.ClosedAssignment)
                self.assertIsInstance(reply.permission, placement.PermissionConsumed)
                self.assertEqual(len(fixture.server.assignments), 1)

    def test_a_released_claim_waits_for_its_settlement_instead_of_a_final_status(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            claim = adopt_assignment(fixture, request, assignment)
            authorized, = fixture.connect(consume_permission("consume-declined", assignment, claim)).replies()
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            _ = fixture.connect(wire.ExecutionReport("declined", assignment, claim, execution_identity.ExecutionNotStarted(),
                placement.AttemptDeclined("no_tests"), placement.DispatchPathSettled())).replies()
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            fixture.clock.advance(1)
            # The release evidence arrives after the pass that settles reports.
            with mock.patch.object(fixture.server, "_settle_attempt_reports"):
                _ = publish_candidate(fixture, request)
                waiting, = fixture.server.handle_request(request)
            self.assertIsInstance(waiting, wire.PlacementWait)
            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
            _ = fixture.run_pass()
            settled = fixture.server.assignments[key]
            self.assertEqual(settled.state, placement.ClosedAssignment("no_tests"))
            self.assertNotEqual(settled.retry, placement.DoNotRetry("attempt is not settled"))
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)

    def test_an_empty_scan_cannot_close_a_pending_dispatch_before_or_after_restart(self) -> None:
        cases: tuple[tuple[str, placement.AttemptOutcome], ...] = tuple(
            (pending, outcome) for pending in ("claim", "start", "cleanup")
                      for outcome in (placement.PrelaunchRefused("disk"),
                                      placement.AttemptOutcomeUnavailable("the remote start is not settled")))
        cases += (("settled-loss-stale-evidence", placement.AttemptDeclined("lost")),)
        for pending, outcome in cases:
            with self.subTest(pending=pending, outcome=type(outcome).__name__), PlacementFixture() as fixture:
                request = placement_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                authorized, = fixture.connect(consume_permission("consume-pending", assignment, claim)).replies()
                self.assertIsInstance(authorized, wire.FirstAuthorization)
                _ = publish_candidate(fixture, request)
                if pending == "settled-loss-stale-evidence":
                    fixture.clock.advance(1)
                report = wire.ExecutionReport("empty-scan", assignment, claim, execution_identity.ExecutionNotStarted(),
                    outcome, placement.DispatchPathSettled() if pending == "settled-loss-stale-evidence"
                    else placement.DispatchPathPending(pending))
                _ = fixture.connect(report).replies()
                for restart in (False, True):
                    if restart:
                        fixture.restart()
                    waiting, = fixture.connect(request).replies()
                    self.assertIsInstance(waiting, wire.PlacementWait)
                    saved = fixture.server.assignments[execution_identity.attempt_key(assignment.episode, assignment.attempt)]
                    self.assertEqual(saved.assignment, assignment)
                    self.assertIsInstance(saved.state, placement.CurrentAssignment)
                    reply, = fixture.connect(consume_permission(f"repeat-{restart}", assignment, claim)).replies()
                    self.assertIsInstance(reply, wire.DispatchStatus)
                    assert isinstance(reply, wire.DispatchStatus)
                    self.assertIsInstance(reply.permission, placement.PermissionConsumed)
                _ = publish_candidate(fixture, request)
                _ = fixture.connect(replace(report, request_id="path-settled", outcome=placement.PrelaunchRefused("disk"),
                    path=placement.DispatchPathSettled())).replies()
                if pending == "settled-loss-stale-evidence":
                    fixture.clock.advance(180)
                    _ = publish_candidate(fixture, request)
                self.assertNotEqual(assignment_for(fixture, request).attempt, assignment.attempt)

    def test_verify_hands_its_exact_claim_to_a_child_and_keeps_the_coordinator_death_check(self) -> None:
        for ending in ("live", "coordinator-ended", "adapter-ended", "adapter-release-interrupted"):
            coordinator_ends = ending == "coordinator-ended"
            with self.subTest(ending=ending), PlacementFixture() as fixture:
                program = ("import subprocess,sys; child=subprocess.Popen(['sleep','300']); "
                           "print(child.pid,flush=True); sys.stdin.readline(); child.terminate(); child.wait(); "
                           "print('adapter-ended',flush=True); sys.stdin.read()")
                with subprocess.Popen([sys.executable, "-c", program], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as coordinator:
                    try:
                        if coordinator.stdout is None:
                            self.fail("The private coordinator has no output pipe")
                        output = cast(TextIO, coordinator.stdout)
                        self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
                        holder_pid = int(output.readline())
                        owner_start = records.process_start_time(coordinator.pid)
                        holder_start = records.process_start_time(holder_pid)
                        if owner_start is None or holder_start is None:
                            self.fail("The private process tree has no checked start identity")
                        fixture.proc.register(wire.Owner(coordinator.pid, owner_start))
                        fixture.proc.register(wire.Owner(holder_pid, holder_start))
                        write_process(fixture.proc.path, holder_pid, parent=coordinator.pid, start=holder_start)
                        request, repository = mac_claim_request(fixture)
                        request = replace(request, owner=placement.SubmittingOwner(
                            fixture.server.host, coordinator.pid, owner_start), run=wire.RunIdentity(coordinator.pid, owner_start))
                        _ = publish_candidate(fixture, request)
                        assignment = assignment_for(fixture, request)
                        fixture.enter_context(mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(fixture.root / "provider")}))
                        paths = mac_test.state_paths("mac")
                        settings = fixture.root / "mac_test.conf"
                        _ = write_config_fixture(settings,
                            "linux_only.hana=\nmac_skip.hana=\n", template="mac_test")
                        args = mac_test.CliArguments()
                        args.pid, args.worktree, args.what = coordinator.pid, str(repository), "nextest hana"
                        args.repo_root, args.package, args.settings = str(repository), "hana", str(settings)
                        args.target = "mac"
                        with mock.patch.object(mac_test, "start_claim_watcher"), \
                             redirect_stdout(io.StringIO()):
                            self.assertEqual(mac_test.command_claim_wait(args, paths,
                                session=assignment.session, assignment=assignment), 0)
                            reserved, = mac_test.read_claims(paths)
                            identity = claim_state.claim_identity(reserved.record)
                            args.pid, args.from_pid, args.remote = holder_pid, coordinator.pid, assignment.destination.host
                            args.claim_id, args.episode, args.attempt = identity.claim_id, identity.episode, identity.attempt
                            self.assertEqual(mac_test.command_claim(args, paths, watch_claim=False,
                                session=assignment.session, assignment=assignment), 0)
                        transferred, = mac_test.read_claims(paths)
                        self.assertEqual(claim_state.claim_identity(transferred.record), identity)
                        self.assertEqual(transferred.record["pid"], holder_pid)
                        self.assertNotEqual(holder_pid, request.owner.pid)
                        holder = placement.ClaimHolderIdentity(fixture.server.host, holder_pid, holder_start)
                        reference = placement.ProviderClaimReference(assignment.destination.provider,
                            assignment.destination.target, assignment.destination.scope,
                            identity.claim_id, identity.episode, identity.attempt)
                        adopted = placement.AdoptedProviderClaim(reference, holder, assignment.session,
                            assignment.destination.host, "host-generation-a")
                        _ = publish_candidate(fixture, request, claims=(adopted,))
                        before = transferred.path.read_bytes()
                        if coordinator_ends:
                            _ = coordinator.communicate("", timeout=TEST_HANG_GUARD_SECS)
                        _ = fixture.run_pass()
                        reply, = fixture.connect(wire.ConsumePermission("child-consumption", assignment,
                            reference, holder=holder)).replies()
                        self.assertIsInstance(reply, wire.DispatchStatus if coordinator_ends else wire.FirstAuthorization)
                        self.assertEqual(transferred.path.read_bytes(), before)
                        if not coordinator_ends:
                            saved = fixture.server.assignments[execution_identity.attempt_key(assignment.episode, assignment.attempt)]
                            self.assertEqual(saved.holder, holder)
                        if ending in ("adapter-ended", "adapter-release-interrupted"):
                            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                            saved = fixture.server.assignments[key]
                            self.assertIsNone(coordinator.poll())
                            fixture.clock.advance(1)
                            _ = publish_candidate(fixture, request)
                            _ = fixture.run_pass()
                            waiting, = fixture.connect(request).replies()
                            self.assertIsInstance(waiting, wire.PlacementWait)
                            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                            assert coordinator.stdin is not None
                            _ = coordinator.stdin.write("end adapter\n")
                            coordinator.stdin.flush()
                            self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
                            self.assertEqual(output.readline(), "adapter-ended\n")
                            self.assertIsNone(records.process_start_time(holder_pid))
                            self.assertIsNone(coordinator.poll())
                            self.assertIsInstance(saved.permission, placement.PermissionConsumed)
                            assert isinstance(saved.permission, placement.PermissionConsumed)
                            evidence_key = fixture.server.host_evidence_key(request, assignment.destination)
                            stale = replace(fixture.provider_evidence[evidence_key],
                                            observed_at=saved.permission.consumed_at)
                            fixture.provider_evidence[evidence_key] = stale
                            fixture.server.publish_host_evidence(stale)
                            _ = fixture.run_pass()
                            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                            fixture.clock.advance(1)
                            _ = publish_candidate(fixture, request, claims=(adopted,))
                            _ = fixture.run_pass()
                            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                            scope_key = claim_state.claim_fence_scope_key(transferred.path, transferred.record)
                            pending = claim_state.claim_pending_start(paths, transferred.path, transferred.record)
                            pending.parent.mkdir(parents=True, exist_ok=True)
                            _ = pending.write_text("pending startup\n")
                            _ = publish_candidate(fixture, request)
                            _ = fixture.run_pass()
                            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                            if ending == "adapter-release-interrupted":
                                command = offload.prepare_start_fence_command(identity, "mac", scope_key=scope_key)
                                prepared = subprocess.run(["bash", "-c", command],
                                    capture_output=True, text=True, check=False, timeout=5)
                                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                                release_program = """
import os
from pathlib import Path
from pathlib import Path
import signal
import socket
import subprocess
import sys
from unittest import mock
from scripts.mac_test import mac_test
paths = mac_test.StatePaths(Path(sys.argv[1]))
args = mac_test.CliArguments()
args.pid, args.target, args.settings = int(sys.argv[2]), "mac", sys.argv[3]
args.claim_id, args.episode, args.attempt = sys.argv[4:7]
claim = Path(sys.argv[7])
real_run, real_unlink = subprocess.run, Path.unlink

def private_transport(arguments, **options):
    return real_run(["bash", "-c", arguments[-1]], capture_output=True,
                    text=True, check=False, timeout=5)

def kill_before_claim_unlink(path, missing_ok=False):
    if path == claim:
        os.kill(os.getpid(), signal.SIGKILL)
    real_unlink(path, missing_ok=missing_ok)

with mock.patch.object(subprocess, "run", side_effect=private_transport), \
     mock.patch.object(Path, "unlink", kill_before_claim_unlink):
    raise SystemExit(mac_test.command_release(args, paths))
"""
                                interrupted = subprocess.run([sys.executable, "-c", release_program,
                                    str(paths.directory), str(args.pid), str(settings), identity.claim_id,
                                    identity.episode, identity.attempt, str(transferred.path)],
                                    capture_output=True, text=True, check=False, timeout=5)
                                self.assertEqual(interrupted.returncode, -signal.SIGKILL,
                                                 interrupted.stdout + interrupted.stderr)
                                self.assertFalse(pending.exists())
                                self.assertEqual(transferred.path.read_bytes(), before)
                                fence = fixture.root / offload.start_fence_relative(identity, "mac", scope_key=scope_key).with_suffix(".lock")
                                self.assertFalse(fence.exists())
                                _ = publish_candidate(fixture, request, claims=(adopted,))
                                _ = fixture.run_pass()
                                self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                                with mock.patch.object(subprocess, "run", side_effect=AssertionError(
                                        "record-free cleanup must not start SSH")):
                                    self.assertEqual(mac_test.command_release(args, paths), 0)
                                self.assertIsInstance(mac_test.read_run(transferred.path), mac_test.NoRun)
                                _ = publish_candidate(fixture, request)
                            else:
                                pending.unlink()
                            _ = fixture.run_pass()
                            self.assertIsInstance(fixture.server.assignments[key].state, placement.CurrentAssignment)
                            self.assertIsInstance(fixture.server.assignments[key].terminal_report, placement.NoTerminalReport)
                            _ = fixture.connect(wire.ExecutionReport("adapter-lost", assignment, reference,
                                execution_identity.ExecutionNotStarted(), placement.AttemptDeclined("lost"),
                                placement.DispatchPathSettled())).replies()
                            _ = fixture.run_pass()
                            closed = fixture.server.assignments[key]
                            self.assertIsInstance(closed.state, placement.ClosedAssignment)
                            self.assertEqual(closed.terminal_report, placement.TerminalAttemptReport(
                                placement.AttemptDeclined("lost"), placement.DispatchPathSettled(), fixture.clock.now()))
                            self.assertIsNone(coordinator.poll())
                            self.assertEqual(len(fixture.server.assignments), 1)
                            fixture.clock.advance(180)
                            _ = publish_candidate(fixture, request)
                            replacement = assignment_for(fixture, request)
                            self.assertNotEqual(replacement.attempt, assignment.attempt)
                            self.assertEqual(replacement.owner, assignment.owner)
                            self.assertEqual(replacement.since, assignment.since)
                    finally:
                        if coordinator.poll() is None:
                            _ = coordinator.communicate("", timeout=TEST_HANG_GUARD_SECS)

    def test_reader_assigns_supported_profile_steps_and_refuses_unknown_steps_for_good(self) -> None:
        for step in ("nextest", "clippy", "mend-check", "mend", "check", "doc", "build", "unknown"):
            with self.subTest(step=step), PlacementFixture() as fixture:
                repository = fixture.root / "hana"
                (repository / ".git").mkdir(parents=True)
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                    "targets=box\nkind.box=ssh\nplatform.box=macos\nsettings.box=box.conf\n"
                    + "enabled.box=on\nlanes.box.hana=1\n" + UNREACHABLE_WAIT_FIXTURE)
                _ = write_config_fixture(fixture.root / "box.conf",
                    "host=fixture-box\nlinux_only.hana=\n", template="mac_test")
                request = placement_request(fixture)
                assert isinstance(request.profile, records.StepProfile)
                destination = placement.PlacementDestination("mac", "box", "fixture-box", RepositoryScope("hana"))
                # Only a saved record has no command kind; the reader then reads the kind from the step name.
                kind = placement.CommandKindNotSent() if step == "unknown" else request.constraints.command_kind
                request = replace(request, profile=replace(request.profile, step=step), constraints=replace(
                    request.constraints, repository=str(repository), candidates=(placement.PlacementCandidate(destination),),
                    command_kind=kind))
                key = fixture.server.host_evidence_key(request, destination)
                fixture.server.host_requests[key] = request

                def ssh_reply(arguments: Sequence[str],
                              deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.CommandOutput:
                    self.assertEqual(arguments[0], "ssh")
                    self.assertEqual(arguments[-2], "fixture-box")
                    self.assertIn(free_space.IMPORTANT_USAGE_KEY, arguments[-1])
                    self.assertIsInstance(deadline, command_capture.CommandTimeLimit)
                    return offload.CommandOutput(0, "free_gib=1000\nhost=fixture-box\nrc=0\n", "")

                with mock.patch.object(offload.ProcessController, "capture", side_effect=ssh_reply):
                    evidence = fixture.read_host_evidence(key)
                fixture.server.publish_host_evidence(evidence)
                if step == "unknown":
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    self.assertEqual(evidence.eligibility, placement.FixedExclusion("command"))
                    reply, = fixture.server.handle_request(request)
                    assert isinstance(reply, wire.DispatchStatus)
                    self.assertEqual(reply.retry, placement.DoNotRetry("command"))
                else:
                    self.assertEqual(assignment_for(fixture, request).destination, destination)

    def target_settings_fixture(self, fixture: PlacementFixture, *, platform: str = "linux"
                                ) -> tuple[Path, wire.PlacementRequest, placement.PlacementDestination]:
        _ = write_config_fixture(fixture.root / "build_targets.conf",
            f"targets=fixture,healthy\nkind.fixture=ssh\nplatform.fixture={platform}\nsettings.fixture=target.conf\n"
            + "enabled.fixture=on\nlanes.fixture.hana=1\nenabled.healthy=on\nlanes.healthy.hana=1\n"
            + "kind.healthy=ssh\nplatform.healthy=linux\nsettings.healthy=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        # The live policy refuses a Linux SSH step at the ask; these tests read host evidence for a hand-built candidate.
        _ = self.enterContext(mock.patch.object(build_targets, "current_fixed_eligibility", return_value={}))
        settings = fixture.root / "target.conf"
        _ = write_config_fixture(settings, "host=fixture\nexecution_transport=ssh\n"
                                 + "probe_timeout_s=10\nkinds=check\n", template="mac_test")
        repository = fixture.root / "hana"
        (repository / ".git").mkdir(parents=True)
        request = placement_request(fixture)
        destination = replace(request.constraints.candidates[0].destination,
                              provider="mac" if platform == "macos" else "ssh", target="fixture", host="fixture")
        request = replace(request, constraints=replace(request.constraints, repository=str(repository),
            command_kind="check", candidates=(placement.PlacementCandidate(destination),)))
        return settings, request, destination

    def test_placement_reads_the_repository_identities_once_for_each_checkout(self) -> None:
        # natedev 10:20 HKT Dec 15: each placement request and each pass started Git processes for every waiting step,
        # so the loop answered no query for 0.5 s at a time (builds fault).
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=fixture\nkind.fixture=ssh\nplatform.fixture=macos\nsettings.fixture=target.conf\n"
                + "enabled.fixture=on\nlanes.fixture.hana=1\n" + UNREACHABLE_WAIT_FIXTURE)
            _ = write_config_fixture(fixture.root / "target.conf", "host=fixture\nexecution_transport=ssh\n"
                                     + "probe_timeout_s=10\nkinds=check\n", template="mac_test")
            repository = fixture.root / "hana"
            _ = subprocess.run(["git", "init", "-q", str(repository)], check=True)
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, repository=str(repository),
                                                           command_kind="check"))
            current = cast(Callable[[wire.PlacementRequest], dict[str, placement.AllowedHost | placement.FixedExclusion]],
                           getattr(fixture.server, "_current_fixed_eligibility"))
            configured = cast(Callable[[wire.PlacementRequest, str, service.RepositoryIdentities],
                                       tuple[placement.PlacementCandidate, ...] | str],
                              getattr(service, "_configured_candidates"))
            with (mock.patch.object(eligibility, "repository_identity", wraps=eligibility.repository_identity) as identity,
                  mock.patch.object(claim_state, "mac_repository_identity",
                                    wraps=claim_state.mac_repository_identity) as mac_identity):
                # Each pass reads the live eligibility of each waiting step.
                passes: list[dict[str, placement.AllowedHost | placement.FixedExclusion]] = []
                for _ in range(2):
                    _ = fixture.run_pass()
                    passes.append(current(request))
                self.assertEqual((identity.call_count, mac_identity.call_count), (1, 1))
                # Each placement ask builds the step's candidates with the service's map.
                asked = [configured(request, "", fixture.server.repository_identities) for _ in range(2)]
            self.assertEqual((identity.call_count, mac_identity.call_count), (1, 1))
            self.assertEqual(asked[0], asked[1])
            self.assertIsInstance(asked[0], tuple)
            self.assertEqual(passes[0], passes[1])
            self.assertIn("fixture", passes[0])

    def commit_settings(self, settings: Path) -> None:
        git = ("git", "-C", str(settings.parent))
        _ = subprocess.run((*git, "init", "-q"), check=True)
        _ = subprocess.run((*git, "add", settings.name), check=True)
        _ = subprocess.run((*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                            "commit", "-qm", "Save the usable settings"), check=True)

    def read_target(self, fixture: PlacementFixture, request: wire.PlacementRequest) -> placement.HostEvidence:
        key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
        fixture.server.host_requests[key] = request
        return fixture.read_host_evidence(key)

    def test_bad_needed_key_uses_the_committed_value_with_one_anomaly(self) -> None:
        with PlacementFixture() as fixture, fixture.loop_turn():
            settings, request, destination = self.target_settings_fixture(fixture, platform="macos")
            _ = write_config_fixture(settings, "linux_only.hana=\n", template="mac_test")
            self.commit_settings(settings)
            _ = settings.write_text(settings.read_text().replace("execution_transport=ssh", "execution_transport=broken"))
            warnings = io.StringIO()
            with (redirect_stderr(warnings), mock.patch.object(offload.ProcessController, "capture",
                                                               return_value=offload.CommandOutput(0, "free_gib=1000\nhost=fixture\nrc=0\n", ""))):
                evidence = self.read_target(fixture, request)
                fixture.server.publish_host_evidence(evidence)
                self.assertEqual(assignment_for(fixture, request).destination, destination)
            self.assertEqual(warnings.getvalue().count("execution_transport='broken'"), 1)

    def test_bad_needed_key_only_excludes_its_target(self) -> None:
        with PlacementFixture() as fixture, fixture.loop_turn():
            settings, request, destination = self.target_settings_fixture(fixture, platform="macos")
            _ = settings.write_text(settings.read_text().replace("probe_timeout_s=10", "probe_timeout_s=broken"))
            registry = fixture.root / "build_targets.conf"
            _ = registry.write_text(registry.read_text().replace("platform.healthy=linux", "platform.healthy=macos"))
            healthy = replace(destination, target="healthy")
            healthy_only = replace(request, constraints=replace(request.constraints,
                candidates=(placement.PlacementCandidate(healthy),)))
            request = replace(request, constraints=replace(request.constraints,
                candidates=(*request.constraints.candidates, *healthy_only.constraints.candidates)))
            with redirect_stderr(io.StringIO()):
                evidence = self.read_target(fixture, request)
                assert isinstance(evidence, placement.HostEvidenceUnavailable), evidence
                self.assertIn("probe_timeout_s='broken'", evidence.reason)
                _ = publish_candidate(fixture, healthy_only)
                self.assertEqual(assignment_for(fixture, request).destination, healthy)
            unavailable = fixture.server.host_evidence_key(request, destination)
            self.assertNotIn(unavailable, fixture.server.host_readers)

    def test_bad_probe_timeout_leaves_no_subscription_after_pruning(self) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            settings, request, destination = self.target_settings_fixture(fixture)
            good = settings.read_text()
            bad = fixture.server.host_evidence_key(request, destination)
            _ = settings.write_text(good.replace("probe_timeout_s=10", "probe_timeout_s=broken"))
            reader = cast(Callable[[placement.HostEvidenceKey, float], service.HostEvidenceReader],
                          getattr(fixture.server, "_host_evidence_reader"))
            prune = cast(Callable[[], None], getattr(fixture.server, "_prune_host_evidence"))
            with redirect_stderr(io.StringIO()), self.assertRaises(conf.Unusable):
                _ = reader(bad, 1)
            _ = settings.write_text(good.replace("probe_timeout_s=10", "probe_timeout_s=12"))
            repaired = fixture.server.host_evidence_key(request, destination)
            fresh = reader(repaired, 1)
            fixture.server.placement_requests[request.episode] = request
            fixture.server.placement_host_keys[(request.episode, destination)] = repaired
            prune()
            self.assertEqual(set(fresh.worker.subscriptions), {repaired})

    def test_repaired_key_reports_the_same_bad_value_again(self) -> None:
        with PlacementFixture() as fixture:
            settings, request, destination = self.target_settings_fixture(fixture)
            self.commit_settings(settings)
            good = settings.read_text()
            bad = good.replace("probe_timeout_s=10", "probe_timeout_s=broken")
            timeout = cast(Callable[[placement.HostEvidenceKey], float], getattr(fixture.server, "_host_probe_timeout"))
            with redirect_stderr(io.StringIO()) as warnings:
                for contents in (bad, good, bad):
                    _ = settings.write_text(contents)
                    key = fixture.server.host_evidence_key(request, destination)
                    self.assertEqual(timeout(key), 10)
                    self.assertEqual(timeout(key), 10)
            self.assertEqual(warnings.getvalue().count("probe_timeout_s='broken'"), 2)

    def test_mac_evidence_key_ignores_aws_settings(self) -> None:
        from scripts.build_targets import target_config

        with PlacementFixture() as fixture:
            _settings, request, destination = self.target_settings_fixture(fixture, platform="macos")
            before = fixture.server.host_evidence_key(request, destination)
            _ = (fixture.root / "aws_target.conf").write_text("changed=1\n")
            with mock.patch.object(target_config, "read_execution_transport", wraps=target_config.read_execution_transport) as read:
                self.assertEqual(fixture.server.host_evidence_key(request, destination), before)
            read.assert_not_called()

    def test_an_ssh_busy_step_cannot_share_a_newer_lower_free_reading(self) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            _settings, higher, _destination = self.target_settings_fixture(fixture)
            higher = replace(higher, since=fixture.clock.now() - 60)
            lower_session = OwningSession("lower-session")
            lower = placement_request(fixture, session=lower_session, since=fixture.clock.now() - 10)
            lower = replace(lower, constraints=replace(higher.constraints, session=lower_session))
            self.assertIsInstance(fixture.connect(higher).replies()[-1], wire.PlacementWait)
            self.assertIsInstance(fixture.connect(lower).replies()[-1], wire.PlacementWait)
            _ = publish_candidate(fixture, higher, placement.TemporaryExclusion("busy"))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, lower)
            _ = fixture.run_pass()
            self.assertNotIn(higher.episode, fixture.server.current_assignments,
                             "The lower SSH reading gave the busy step a slot.")

    def test_overlapping_snapshots_report_each_bad_edit_once(self) -> None:
        with PlacementFixture() as fixture, conf.report_key_changes(), redirect_stderr(io.StringIO()) as warnings:
            settings, _request, _destination = self.target_settings_fixture(fixture)
            self.commit_settings(settings)
            good = settings.read_text()
            bad = good.replace("probe_timeout_s=10", "probe_timeout_s=broken")
            old_valid = conf.read(settings)
            _ = settings.write_text(bad)
            old_bad = conf.read(settings)
            self.assertEqual(old_bad.number("probe_timeout_s"), 10)
            self.assertEqual(old_valid.number("probe_timeout_s"), 10)
            self.assertEqual(conf.read(settings).number("probe_timeout_s"), 10)
            self.assertEqual(warnings.getvalue().count("probe_timeout_s='broken'"), 1)

            _ = settings.write_text(good)
            self.assertEqual(conf.read(settings).number("probe_timeout_s"), 10)
            _ = settings.write_text(bad)
            self.assertEqual(conf.read(settings).number("probe_timeout_s"), 10)
            self.assertEqual(old_bad.number("probe_timeout_s"), 10)
            self.assertEqual(warnings.getvalue().count("probe_timeout_s='broken'"), 2)

    def test_older_request_without_a_reader_cannot_hold_a_newer_reading(self) -> None:
        with PlacementFixture() as fixture, fixture.loop_turn(), redirect_stderr(io.StringIO()):
            settings, older, destination = self.target_settings_fixture(fixture)
            _ = settings.write_text(settings.read_text().replace("probe_timeout_s=10", "probe_timeout_s=broken"))
            server = fixture.server
            request_evidence = cast(Callable[[wire.PlacementRequest, placement.PlacementDestination], placement.HostEvidence],
                                    getattr(server, "_request_host_evidence"))
            self.assertIsInstance(request_evidence(older, destination), placement.HostEvidenceUnavailable)
            older_key = server.placement_host_keys[(older.episode, destination)]
            self.assertNotIn(older_key, server.host_readers)
            candidate = placement.CandidateEligibility(destination, placement.EvidenceNeeded("probe unavailable"))
            make_hold = cast(Callable[[wire.PlacementRequest, placement.CandidateEligibility,
                                      dict[tuple[str, placement.PlacementDestination], float]], service.PlacementHold | None],
                             getattr(server, "_placement_hold"))
            hold = make_hold(older, candidate, {})

            fixture.clock.advance(1)
            younger = replace(older, episode="younger",
                constraints=replace(older.constraints, session=OwningSession("younger")))
            evidence = publish_candidate(fixture, younger)
            server.placement_host_keys[(younger.episode, destination)] = evidence.key
            held_for_older = cast(Callable[[placement.PlacementDestination, float, list[service.PlacementHold],
                dict[tuple[str, placement.PlacementDestination], float]], bool], getattr(server, "_held_for_older"))
            self.assertFalse(held_for_older(destination, evidence.observed_at, [hold] if hold is not None else [], {}))
            self.assertIsNone(hold)

    def client_constraints(self, request: wire.PlacementRequest) -> placement.PlacementConstraints:
        from scripts.build_targets import build_targets

        arguments = request.constraints
        assert isinstance(arguments.command_kind, str)
        return build_targets.fixed_placement_constraints(Path(arguments.repository), arguments.package,
            arguments.command_kind, arguments.command, arguments.session, arguments.source_key)

    def test_fixed_candidates_ignore_bad_cleanup_settings(self) -> None:
        with PlacementFixture() as fixture, redirect_stderr(io.StringIO()) as warnings:
            settings, request, _destination = self.target_settings_fixture(fixture, platform="macos")
            _ = mac_claim_request(fixture)
            before = self.client_constraints(request)
            timeout = conf.read(settings).text("leftover_timeout_s")
            _ = settings.write_text(settings.read_text().replace(
                f"leftover_timeout_s={timeout}", "leftover_timeout_s=broken"))
            self.assertEqual(self.client_constraints(request), before)
            self.assertTrue(any(candidate.destination.target == "fixture" and candidate.eligibility == ALLOWED_HOST
                                for candidate in before.candidates))
            self.assertEqual(warnings.getvalue(), "")

    def test_bad_registry_neighbor_does_not_stop_healthy_placement(self) -> None:
        from scripts.build_targets import build_targets, target_config

        with PlacementFixture() as fixture, redirect_stderr(io.StringIO()):
            settings, request, destination = self.target_settings_fixture(fixture)
            healthy_settings = fixture.root / "mac_test.conf"
            _ = write_config_fixture(healthy_settings, "host=healthy\nkinds=check\n")
            _ = mac_claim_request(fixture)
            scope = RepositoryScope("hana", HANA_REPOSITORY)
            destination = replace(destination, provider="mac", target="healthy", host="healthy", scope=scope)
            request = replace(request, constraints=replace(request.constraints,
                candidates=(placement.PlacementCandidate(destination),)))
            registry = fixture.root / "build_targets.conf"
            _ = registry.write_text(registry.read_text().replace("platform.healthy=linux", "platform.healthy=macos"))

            def check_healthy() -> None:
                target = records.effective_target("healthy", placement.ConfiguredProviderSettings())
                self.assertEqual(target, target_config.SshTarget("healthy", "macos", healthy_settings))
                self.assertEqual(claim_state.state_paths("healthy").platform, "macos")
                with mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(100, "healthy")):
                    evidence = self.read_target(fixture, request)
                assert isinstance(evidence, placement.FreshHostEvidence), evidence
                self.assertEqual(evidence.eligibility, ALLOWED_HOST)
                self.assertTrue(any(candidate.destination.target == "healthy" and candidate.eligibility == ALLOWED_HOST
                                    for candidate in self.client_constraints(request).candidates))
                args = build_targets.CliArguments()
                args.target, args.kind, args.repo_root = "healthy", "check", request.constraints.repository
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(build_targets.command_constraints(args), 0)
                self.assertIn("healthy\teligible", output.getvalue())

            settings.unlink()
            with self.subTest(neighbor="missing file"):
                check_healthy()
            _ = registry.write_text(registry.read_text().replace("platform.fixture=linux", "platform.fixture=broken"))
            with self.subTest(neighbor="invalid registry entry"):
                check_healthy()

    def test_a_probe_that_never_returns_ends_at_its_limit_as_unreachable(self) -> None:
        # builds Dec 13: a reader whose probe never returns held its steps with no end.
        with PlacementFixture() as fixture:
            _, request, destination = self.target_settings_fixture(fixture, platform="macos")
            key = fixture.server.host_evidence_key(request, destination)
            answer = placement.FreshHostEvidence(key, fixture.clock.now(), "host-generation-a", ALLOWED_HOST)
            release = threading.Event()
            calls: list[threading.Thread] = []

            def probe(asked: placement.HostEvidenceKey) -> placement.HostEvidence:
                self.assertEqual(asked, key)
                calls.append(threading.current_thread())
                if len(calls) == 1:
                    _ = release.wait()
                return answer

            worker = ManualEvidenceWorker(key, probe, fixture.clock, fixture.server.reading_events, 0.05, timeout=0.05)
            try:
                worker.probe_key(key)
                unreachable = worker.evidence(key)
                assert isinstance(unreachable, placement.HostEvidenceUnavailable), unreachable
                self.assertEqual(unreachable.reason, service.PROBE_UNREACHABLE)
                # The late call holds no worker lock.
                self.assertTrue(worker.lock.acquire(timeout=1))
                worker.lock.release()
                # No second call starts beside the late call.
                worker.probe_key(key)
                self.assertEqual(len(calls), 1)
                self.assertEqual(cast(placement.HostEvidenceUnavailable, worker.evidence(key)).reason,
                                 service.PROBE_UNREACHABLE)
                # The late answer writes nothing.
                held = worker.evidence(key)
                release.set()
                calls[0].join(5)
                self.assertFalse(calls[0].is_alive())
                self.assertEqual(worker.evidence(key), held)
                # The next pass reads again.
                worker.probe_key(key)
                self.assertEqual(len(calls), 2)
                self.assertEqual(worker.evidence(key), answer)
            finally:
                release.set()
                worker.close()

    def test_an_unchanged_allowed_host_waits_for_the_next_due_pass(self) -> None:
        # L2074: each local AllowedHost reading woke the loop, so 20 waiting steps held passes at the minimum gap.
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, candidates=(local_candidate(fixture),)))
            key = fixture.server.host_evidence_key(request, local_candidate(fixture).destination)
            answers = [ALLOWED_HOST, ALLOWED_HOST, placement.TemporaryExclusion("fixture hold")]

            def probe(asked: placement.HostEvidenceKey) -> placement.HostEvidence:
                fixture.clock.advance(1)
                return placement.FreshHostEvidence(asked, fixture.clock.now(), "", answers.pop(0))

            wake = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)

            def woke() -> bool:
                try:
                    _ = os.eventfd_read(wake)
                except BlockingIOError:
                    return False
                return True

            worker = ManualEvidenceWorker(key, probe, fixture.clock, wake, 1, timeout=0)
            try:
                worker.probe_key(key)
                self.assertTrue(woke())
                worker.probe_key(key)
                self.assertFalse(woke())
                worker.probe_key(key)
                self.assertTrue(woke())
            finally:
                worker.close()
                os.close(wake)

    def probe_mac_steps(self, mirror_root: str, packages: tuple[str, ...] = ("hana",)
                        ) -> tuple[list[placement.FreshHostEvidence], str]:
        with PlacementFixture() as fixture:
            settings, request, destination = self.target_settings_fixture(fixture, platform="macos")
            _ = write_config_fixture(settings, "linux_only.hana=\n")
            _ = write_config_fixture(fixture.root / "mac_test.conf", f"mirror_root={mirror_root}\n")
            reply = offload.CommandOutput(0, "free_gib=1000\nhost=fixture\nrc=0\n", "")

            server = fixture.server
            keys: list[placement.HostEvidenceKey] = []
            for package in packages:
                step = replace(request, constraints=replace(request.constraints, package=package))
                key = server.host_evidence_key(step, destination)
                server.host_requests[key] = step
                keys.append(key)
            worker = ManualEvidenceWorker(keys[0], fixture.read_host_evidence, fixture.clock, server.reading_events, 1,
                                          timeout=5)
            readings: list[placement.FreshHostEvidence] = []
            try:
                for key in keys[1:]:
                    worker.request(key, 5)
                with mock.patch.object(offload.ProcessController, "capture", return_value=reply) as capture:
                    worker.probe_mac_cycle()
                for key in keys:
                    evidence = worker.evidence(key)
                    assert isinstance(evidence, placement.FreshHostEvidence), evidence
                    readings.append(evidence)
            finally:
                worker.close()
            capture.assert_called_once()
            return readings, cast(list[str], capture.call_args.args[0])[-1]

    def test_mac_probe_allows_a_step_without_an_old_mirror(self) -> None:
        (evidence,), script = self.probe_mac_steps("~/fixture-mirrors")
        self.assertEqual(evidence.eligibility, ALLOWED_HOST)
        self.assertNotIn("mirror_setup", script)
        self.assertNotIn("fixture-mirrors", script)

    def test_mac_probe_excludes_a_step_with_an_unusable_mirror_root(self) -> None:
        with mock.patch.object(offload, "mac_mirror_root", wraps=offload.mac_mirror_root) as read_root:
            readings, _ = self.probe_mac_steps("/invalid", ("hana", "second", "third"))
        for evidence in readings:
            assert isinstance(evidence.eligibility, placement.TemporaryExclusion), evidence.eligibility
            self.assertIn("mirror_root", evidence.eligibility.reason)
        read_root.assert_called_once_with()

    def test_edit_during_read_uses_the_stamp_of_the_read_contents(self) -> None:
        with PlacementFixture() as fixture, conf.report_key_changes(), redirect_stderr(io.StringIO()) as warnings:
            settings, _request, _destination = self.target_settings_fixture(fixture)
            self.commit_settings(settings)
            bad = settings.read_text().replace("probe_timeout_s=10", "probe_timeout_s=broken")
            with settings.open(encoding="utf-8") as stream:
                read = stream.read

                def edit_and_read() -> str:
                    with io.open(settings, "w", encoding="utf-8") as changed:
                        _ = changed.write(bad)
                    return read()

                with (mock.patch.object(Path, "open", return_value=stream),
                      mock.patch.object(stream, "read", side_effect=edit_and_read)):
                    first = conf.read(settings)

            self.assertEqual(first.number("probe_timeout_s"), 10)
            self.assertEqual(conf.read(settings).number("probe_timeout_s"), 10)
            self.assertEqual(warnings.getvalue().count("probe_timeout_s='broken'"), 1)

    def test_bad_probe_timeout_leaves_no_request_after_pruning(self) -> None:
        with PlacementFixture() as fixture, fixture.loop_turn(), redirect_stderr(io.StringIO()):
            settings, request, destination = self.target_settings_fixture(fixture)
            _ = settings.write_text(settings.read_text().replace("probe_timeout_s=10", "probe_timeout_s=broken"))
            key = fixture.server.host_evidence_key(request, destination)

            reply, = fixture.server.handle_request(request)

            self.assertIsInstance(reply, wire.PlacementWait)
            self.assertNotIn(key, fixture.server.host_requests)

    def test_free_now_ignores_bad_leftover_timeout(self) -> None:
        with PlacementFixture() as fixture, redirect_stderr(io.StringIO()) as warnings:
            settings, request, destination = self.target_settings_fixture(fixture)
            good = settings.read_text()
            timeout = conf.read(settings).text("leftover_timeout_s")
            _ = settings.write_text(good.replace(f"leftover_timeout_s={timeout}", "leftover_timeout_s=broken"))
            paths = mac_test.state_paths(destination.target)
            self.assertEqual(mac_test.free_now(paths, settings, Path(request.constraints.repository)), "free")
            self.assertEqual(warnings.getvalue(), "")

    def test_unreadable_mac_settings_allow_local_placement(self) -> None:
        with PlacementFixture() as fixture, redirect_stderr(io.StringIO()):
            request = placement_request(fixture)
            mac, = request.constraints.candidates
            local = local_candidate(fixture)
            request = replace(request, prerequisite=placement.TokenRequired(), constraints=replace(
                request.constraints, candidates=(mac, local)))
            mac_settings = fixture.root / "mac_test.conf"
            read_bytes = conf.read_bytes

            def read_settings(path: Path) -> conf.ConfigurationBytes:
                if path == mac_settings:
                    raise PermissionError("The Mac settings are unreadable")
                return read_bytes(path)

            with mock.patch.object(conf, "read_bytes", side_effect=read_settings):
                reply, = fixture.connect(request).replies()
                assert isinstance(reply, wire.PlacementWait), reply
                eligibility = {row.destination: row.eligibility for row in reply.eligibility}
                self.assertEqual(eligibility[local.destination], ALLOWED_HOST)
                mac_eligibility = eligibility[mac.destination]
                assert isinstance(mac_eligibility, placement.EvidenceNeeded), mac_eligibility
                self.assertIn("The Mac settings are unreadable", mac_eligibility.reason)

                _ = fixture.connect(wire.PrerequisiteReport(
                    "token-checked", request.episode, request.owner, placement.TokenHeld())).replies()
                granted, = fixture.connect(request).replies()
                self.assertIsInstance(granted, wire.LocalPlacementGranted)

    def test_admission_starts_probe_recovery_and_execution_keeps_the_host_override(self) -> None:
        from scripts.build_targets import build_targets
        from scripts.copies import copies

        with PlacementFixture() as fixture:
            settings, request, destination = self.target_settings_fixture(fixture, platform="macos")
            _, worktree = mac_claim_request(fixture)
            host = conf.local_host_key_name()
            good = settings.read_text() + f"\n# range: 1..\nprobe_timeout_s.{host}=31\n"
            broken = "\n".join("floor_sweep_timeout_s=broken" if line.startswith("floor_sweep_timeout_s=") else line
                               for line in good.splitlines()) + "\n"
            _ = settings.write_text(broken)
            state = eligibility.state_directory(destination.target)
            state.mkdir(parents=True, exist_ok=True)
            _ = (state / "failed_probe").write_text(str(time.time() + 300))
            with mock.patch.object(build_targets, "start_probe_recovery") as start:
                evidence = self.read_target(fixture, request)
                assert isinstance(evidence, placement.FreshHostEvidence), evidence
                self.assertEqual(evidence.eligibility, ALLOWED_HOST)
                start.assert_called_once()

            _ = settings.write_text(good)
            args = build_targets.CliArguments()
            args.target, args.repo_root, args.kind = destination.target, request.constraints.repository, "check"
            mirror = claim_state.mac_repository_identity(str(worktree))
            assert isinstance(mirror, claim_state.ResolvedMacMirror), mirror

            def claim(controller: offload.ProcessController, *_args: object,
                      **_kwargs: object) -> offload.FreshMacClaim:
                controller.mac_repository = mirror.claim_repository()
                return offload.FreshMacClaim()

            checkout = fixture.root / "build/hana/mac"

            @contextmanager
            def hold_folder(*_args: object) -> Generator[None]:
                token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(checkout))
                try:
                    yield
                finally:
                    offload.offload_fixed_folder.reset(token)

            def probe_folder(*_args: object) -> offload.ProbeSnapshot:
                self.assertEqual(offload.offload_fixed_folder.get(), offload.HeldOffloadFolder(checkout))
                return offload.ProbeSnapshot(100, "fixture")

            with (mock.patch.object(copies, "remote_lease", return_value=nullcontext()),
                  mock.patch.object(offload, "request_mirror"),
                  mock.patch.object(offload, "claim_for_run", side_effect=claim),
                  mock.patch.object(offload, "remote_fixed_folder", side_effect=hold_folder),
                  mock.patch.object(offload, "copy_tracked_scripts", return_value=True),
                  mock.patch.object(offload, "copy_tree_with_key", return_value=offload.CopiedTree(offload.KnownTreeKey("source"))),
                  mock.patch.object(offload, "probe_mac", side_effect=probe_folder) as probe,
                  mock.patch.object(offload, "release_claim")):
                args.recovery_fd = os.open(os.devnull, os.O_RDONLY)
                self.assertEqual(build_targets.command_recover_probe(args), 0)

            probe.assert_called_once()
            config = cast(eligibility.OffloadConfig, probe.call_args.args[1])
            self.assertEqual(config.probe_timeout_s, 31)

    def test_each_mac_run_kind_is_admitted_on_the_mac_and_refused_on_a_linux_target(self) -> None:
        cases: tuple[tuple[str, placement.CommandKind | placement.CommandKindNotSent, str], ...] = (
            *((kind, kind, "macos") for kind in placement.MAC_RUN_KINDS),
            *((kind, kind, "linux") for kind in placement.MAC_RUN_KINDS),
            ("zsh", placement.CommandKindNotSent(), "macos"),
            ("nextest", placement.CommandKindNotSent(), "linux"))
        for step, sent, platform in cases:
            with self.subTest(kind=sent, platform=platform), PlacementFixture() as fixture:
                repository = fixture.root / "hana"
                (repository / ".git").mkdir(parents=True)
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                    f"targets=box\nkind.box=ssh\nplatform.box={platform}\nsettings.box=box.conf\n"
                    + "enabled.box=on\nlanes.box.hana=1\n" + UNREACHABLE_WAIT_FIXTURE)
                _ = write_config_fixture(fixture.root / "box.conf",
                    "host=fixture-box\nkinds=test,lint,check,doc,build\n", template="mac_test")
                request = placement_request(fixture)
                assert isinstance(request.profile, records.StepProfile)
                destination = placement.PlacementDestination("ssh", "box", "fixture-box", RepositoryScope("hana"))
                request = replace(request, profile=replace(request.profile, step=step), constraints=replace(
                    request.constraints, repository=str(repository), command_kind=sent,
                    candidates=(placement.PlacementCandidate(destination),)))
                key = fixture.server.host_evidence_key(request, destination)
                fixture.server.host_requests[key] = request
                reachable = offload.CommandOutput(0, "", "")
                with (mock.patch.object(offload.ProcessController, "capture", return_value=reachable),
                      mock.patch.object(mac_test, "free_now", return_value="free")):
                    evidence = fixture.read_host_evidence(key)
                fixture.server.publish_host_evidence(evidence)
                if sent in placement.MAC_RUN_KINDS and platform == "macos":
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    self.assertEqual(evidence.eligibility, placement.AllowedHost())
                    self.assertEqual(assignment_for(fixture, request).destination, destination)
                elif isinstance(sent, placement.CommandKindNotSent) and platform == "linux":
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    refusal = placement.TemporaryExclusion("target does not permit this command")
                    self.assertEqual(evidence.eligibility, refusal)
                    reply, = fixture.server.handle_request(request)
                    assert isinstance(reply, wire.PlacementWait), reply
                    self.assertEqual(reply.eligibility, (placement.CandidateEligibility(destination, refusal),))
                else:
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    self.assertEqual(evidence.eligibility, placement.FixedExclusion("command"))
                    reply, = fixture.server.handle_request(request)
                    assert isinstance(reply, wire.DispatchStatus)
                    # List 2602: each pass reads the target's kinds again, so the configured refusal comes first.
                    self.assertEqual(reply.retry, placement.DoNotRetry(
                        "command" if isinstance(sent, placement.CommandKindNotSent) else "target does not permit this command"))

    def test_each_command_kind_reads_its_own_host_evidence(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            destination = request.constraints.candidates[0].destination
            kinds: tuple[placement.CommandKind | placement.CommandKindNotSent, ...] = (
                *placement.MAC_RUN_KINDS, "test", placement.CommandKindNotSent())
            keys = {fixture.server.host_evidence_key(replace(request, constraints=replace(
                request.constraints, command_kind=kind)), destination) for kind in kinds}
            self.assertEqual(len(keys), len(kinds))

    def test_each_mac_run_kind_returns_its_mac_placement_with_a_cancel(self) -> None:
        for kind in placement.MAC_RUN_KINDS:
            with self.subTest(kind=kind), PlacementFixture() as fixture:
                request = placement_request(fixture)
                request = replace(request, constraints=replace(request.constraints, command_kind=kind))
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                # mac_queue_run returns the placement this way after each run.
                reply, = fixture.server.handle_request(wire.CancelPlacement(
                    "return", request.episode, request.owner, "the Mac run ended with status 0"))
                self.assertIsInstance(reply, wire.Ok)
                self.assertNotIn(request.episode, fixture.server.current_assignments)
                self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("cancelled"))

    def test_a_busy_mac_holds_a_mac_run_kind(self) -> None:
        with PlacementFixture() as fixture:
            repository = fixture.root / "hana"
            (repository / ".git").mkdir(parents=True)
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=box\nkind.box=ssh\nplatform.box=macos\nsettings.box=box.conf\n"
                + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
            _ = write_config_fixture(fixture.root / "box.conf",
                "host=fixture-box\nkinds=test,lint,check,doc,build\n", template="mac_test")
            request = placement_request(fixture)
            destination = placement.PlacementDestination("ssh", "box", "fixture-box", RepositoryScope("hana"))
            request = replace(request, constraints=replace(request.constraints, repository=str(repository),
                command_kind="install", candidates=(placement.PlacementCandidate(destination),)))
            key = fixture.server.host_evidence_key(request, destination)
            fixture.server.host_requests[key] = request
            with mock.patch.object(mac_test, "free_now", return_value="busy"):
                evidence = fixture.read_host_evidence(key)
            assert isinstance(evidence, placement.FreshHostEvidence)
            self.assertEqual(evidence.eligibility, placement.TemporaryExclusion("busy"))

    def test_an_episode_keeps_its_first_constraints_across_a_land_a_busy_target_and_a_restart(self) -> None:
        for revision in ("", *OLDER_CLIENTS, "429f57a6c"):
            with self.subTest(client=revision or "current"), PlacementFixture() as fixture:
                first = placement_request(fixture)
                if revision:
                    # The first request comes from an older client, in the shape that client writes.
                    with pinned_snapshot_reader(revision):
                        older_wire = sys.modules["_pinned_admission_wire"]
                        older = cast(Callable[[str], object], getattr(older_wire, "parse_request"))(wire.encode_request(first))
                        line = cast(Callable[[object], str], getattr(older_wire, "encode_request"))(older)
                    first = cast(wire.PlacementRequest, wire.parse_request(line))
                destination = first.constraints.candidates[0].destination
                _ = publish_candidate(fixture, first, placement.TemporaryExclusion("busy"))
                reply, = fixture.server.handle_request(first)
                if not first.identity.name:
                    # A client older than the identity field names no source, so the queue refuses it.
                    self.assertEqual(reply, wire.Refused(
                        "Refused: this request names no source. The session id 'submitting-session' resolves to "
                        + "no staff row and no session name. Run it from a named session, or set CLAUDE_SESSION_NAME."))
                    continue
                self.assertIsInstance(reply, wire.PlacementWait)
                # A land changes the candidate policy, and the newer client sends its command kind.
                later = replace(first, constraints=replace(first.constraints, command_kind="test", candidates=(
                    placement.PlacementCandidate(destination, placement.FixedExclusion("linux_only")),)))
                reply, = fixture.server.handle_request(later)
                self.assertIsInstance(reply, wire.PlacementWait)
                kept = replace(first, constraints=replace(first.constraints, command_kind="test"))
                self.assertEqual(fixture.server.placement_requests[first.episode].constraints, kept.constraints)
                fixture.restart()
                self.assertEqual(fixture.server.placement_requests[first.episode].constraints, kept.constraints)
                _ = publish_candidate(fixture, kept, placement.TemporaryExclusion("busy"))
                reply, = fixture.server.handle_request(later)
                self.assertIsInstance(reply, wire.PlacementWait)
                _ = publish_candidate(fixture, kept)
                self.assertEqual(assignment_for(fixture, later).destination, destination)

    def test_an_episode_refuses_a_request_with_another_start_or_purpose(self) -> None:
        with PlacementFixture() as fixture:
            first = placement_request(fixture)
            _ = publish_candidate(fixture, first, placement.TemporaryExclusion("busy"))
            reply, = fixture.server.handle_request(first)
            self.assertIsInstance(reply, wire.PlacementWait)
            for changed, later in (("since", replace(first, since=first.since + 1)),
                                   ("purpose", replace(first, purpose=placement.SpeculativeCopy("parent", 1.0)))):
                with self.subTest(changed=changed):
                    reply, = fixture.server.handle_request(later)
                    assert isinstance(reply, wire.Refused)
                    self.assertEqual(reply.reason, "placement episode changed its owner, start, run or purpose")

    def test_a_lost_or_delivered_authorization_never_replays_before_or_after_restart(self) -> None:
        for response in ("lost", "delivered", "delivered_before_next_pass"):
            for restart in (False, True):
                with self.subTest(response=response, restart=restart), PlacementFixture() as fixture:
                    fixture.configure(replay_retention_seconds=1)
                    request = placement_request(fixture)
                    _ = publish_candidate(fixture, request)
                    assignment = assignment_for(fixture, request)
                    self.assertEqual(assignment.destination, request.constraints.candidates[0].destination)
                    self.assertEqual((assignment.episode, assignment.source_key, assignment.owner, assignment.since),
                                     (request.episode, request.constraints.source_key, request.owner, request.since))
                    fixture.restart()
                    self.assertEqual(assignment_for(fixture, request), assignment)
                    claim = adopt_assignment(fixture, request, assignment)
                    consume = replace(consume_permission("consume-first", assignment, claim),
                                      code_version="consume-caller-version")
                    fixture.fault.seen.clear()

                    def durable_authorization(reply: wire.Reply) -> wire.Reply:
                        if isinstance(reply, wire.FirstAuthorization):
                            state = admission_state.read_state(fixture.state_dir)
                            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                            self.assertIsInstance(state.assignments[key].permission, placement.PermissionConsumed)
                            start = records.process_start_time(os.getpid())
                            self.assertIsNotNone(start)
                            self.assertEqual(state.caller_versions[records.run_owner(os.getpid(), str(start))],
                                             consume.code_version)
                            self.assertEqual(fixture.fault.seen.count("after_state_write"), 1)
                        return reply

                    fixture.server.reply_filter = durable_authorization
                    if response == "lost":
                        peer = fixture.connect(consume)
                        for _ in range(4):
                            fixture.server.run_once(0)
                        peer.close()
                    elif response == "delivered":
                        reply, = fixture.connect(consume).replies()
                        self.assertEqual(reply, wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM))
                    else:
                        from scripts.build_queue import admission_client

                        queued, finish = threading.Event(), threading.Event()
                        run_pass = fixture.server.run_pass

                        def hold_next_pass() -> gate.PassResult | gate.UnusableAdmissionConfiguration:
                            if queued.is_set() and not finish.wait(TEST_HANG_GUARD_SECS):
                                raise AssertionError("the test did not release the independent admission pass")
                            return run_pass()

                        def queued_authorization(reply: wire.Reply) -> wire.Reply:
                            reply = durable_authorization(reply)
                            if isinstance(reply, wire.FirstAuthorization):
                                queued.set()
                                fixture.server.next_pass = fixture.clock.monotonic()
                            return reply

                        fixture.server.reply_filter = queued_authorization
                        with mock.patch.object(fixture.server, "run_pass", side_effect=hold_next_pass), \
                             mock.patch.object(admission_client, "LOADED_ADMISSION_CODE_VERSION", consume.code_version), \
                             fixture.serving():
                            try:
                                self.assertEqual(admission_client.consume_permission(consume),
                                                 wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM))
                            finally:
                                finish.set()
                    if restart:
                        fixture.clock.advance(2)
                        _ = fixture.run_pass()
                        fixture.restart()
                    for request_id in (consume.request_id, "another-transport-request"):
                        reply, = fixture.connect(replace(consume, request_id=request_id)).replies()
                        self.assertIsInstance(reply, wire.DispatchStatus)
                        assert isinstance(reply, wire.DispatchStatus)
                        self.assertEqual(reply.assignment, assignment)
                        self.assertIsInstance(reply.permission, placement.PermissionConsumed)
                        self.assertEqual(reply.reason, "launch permission was already consumed")

    def test_closed_unknown_and_changed_assignments_never_receive_authorization(self) -> None:
        for case, reason in (("closed", "the attempt is closed: busy"), ("unknown", "unknown attempt"),
                             ("source", "the request differs from the saved assignment"),
                             ("owner", "the request differs from the saved assignment"), ("claim", "the exact claim is not adopted"),
                             ("stale", "adoption evidence is stale: provider evidence expired"),
                             ("unavailable", "adoption evidence is unavailable: claim read failed")):
            with self.subTest(case=case), PlacementFixture() as fixture:
                request = placement_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                original = assignment
                if case == "closed":
                    _ = fixture.server.handle_request(wire.ClaimFailure("claim-refused", assignment, "busy"))
                    fixture.clock.advance(1)
                    _ = publish_candidate(fixture, request)
                    replacement = assignment_for(fixture, request)
                    self.assertNotEqual(replacement.attempt, assignment.attempt)
                    self.assertEqual(replacement.since, assignment.since)
                elif case == "unknown":
                    assignment = replace(assignment, attempt="unknown-old-attempt")
                    claim = replace(claim, attempt=assignment.attempt)
                elif case == "source":
                    assignment = replace(assignment, source_key=execution_identity.SourceKeyKnown("obsolete-source"))
                elif case == "owner":
                    assignment = replace(assignment, owner=replace(assignment.owner, host="another-coordinator"))
                elif case == "claim":
                    claim = replace(claim, claim_id="another-claim")
                for restart in (False, True):
                    key = fixture.server.host_evidence_key(request, original.destination)
                    if restart:
                        fixture.restart()
                        # A new service has no evidence before its first background read. Without this, "claim" races that read.
                        fixture.server.publish_host_evidence(fixture.provider_evidence[key])
                    if case in ("stale", "unavailable"):
                        evidence = (placement.StaleHostEvidence(key, fixture.clock.now() - 20, "provider evidence expired")
                            if case == "stale" else placement.HostEvidenceUnavailable(key, fixture.clock.now(), "claim read failed"))
                        fixture.provider_evidence[key] = evidence
                        fixture.server.publish_host_evidence(evidence)
                    reply, = fixture.server.handle_request(consume_permission(f"consume-{restart}", assignment, claim))
                    self.assertIsInstance(reply, wire.DispatchStatus)
                    assert isinstance(reply, wire.DispatchStatus)
                    self.assertEqual(reply.reason, reason)
                if case in ("source", "owner", "claim") or case.startswith("generation-"):
                    claim = (replace(claim, claim_id="claim-a") if case.startswith("generation-")
                             else adopt_assignment(fixture, request, original))
                    reply, = fixture.server.handle_request(consume_permission("valid-consumption", original, claim))
                    self.assertEqual(reply, wire.FirstAuthorization(original, claim, item=records.MISSING_ITEM))

    def test_session_evidence_cannot_transfer_a_holders_exemption(self) -> None:
        with PlacementFixture() as fixture:
            holder = placement_request(fixture, session=OwningSession("holder"))
            stranger = placement_request(fixture, session=OwningSession("stranger"))
            unknown = placement_request(fixture, session=NoOwningSession())
            _ = publish_candidate(fixture, holder)
            assigned = assignment_for(fixture, holder)
            fixture.enter_context(mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(fixture.root / "mac-state")}))
            for request in (stranger, unknown):
                with self.subTest(session=request.constraints.session):
                    reply, = fixture.server.handle_request(request)
                    self.assertIsInstance(reply, wire.PlacementWait)
                    write_mac_block("holder")
                    _ = publish_candidate(fixture, request, placement.TemporaryExclusion("blocked"))
                    reply, = fixture.server.handle_request(request)
                    self.assertIsInstance(reply, wire.PlacementWait)
                    assert isinstance(reply, wire.PlacementWait)
                    self.assertEqual(reply.eligibility[0].eligibility, placement.TemporaryExclusion("blocked"))
            self.assertEqual(assignment_for(fixture, holder), assigned)

    def test_execution_hosts_keep_equal_pids_separate_and_never_become_owner_watches(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            with mock.patch.object(fixture.proc, "pidfd", wraps=fixture.proc.pidfd) as watched:
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                reply, = fixture.server.handle_request(consume_permission("consume", assignment, claim))
                self.assertIsInstance(reply, wire.FirstAuthorization)
                executions = tuple(execution_identity.ProcessExecution(host, "generation-a", 700001, "equal-start")
                                   for host in ("fixture-mac", "second-host"))
                self.assertEqual(len(set(executions)), 2)
                for execution in executions:
                    _ = fixture.server.handle_request(wire.ExecutionReport(
                        f"report-{execution.host}", assignment, claim, execution_identity.ObservedExecution(execution)))
                fixture.restart()
            self.assertTrue(watched.call_args_list)
            self.assertEqual({call.args[0] for call in watched.call_args_list}, {request.owner.pid})

    def test_blocked_remote_evidence_keeps_socket_requests_fast_and_retains_the_claim(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure(waiting_pass_seconds=0.05)
            _ = (fixture.root / "mac_test.conf").write_text("# range: 0.001..60\nprobe_timeout_s=0.05\n")
            _ = fixture.run_pass()
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            claim = adopt_assignment(fixture, request, assignment)
            paths = mac_test.StatePaths(fixture.root / "provider")
            paths.directory.mkdir()
            provider = paths.run
            record = {"claim_id": claim.claim_id, "episode": claim.episode, "attempt": claim.attempt,
                      "submitting_session": "submitting-session", "pid": request.owner.pid,
                      "proc_start": request.owner.start_time, "remote_host": assignment.destination.host,
                      "what": "hana tests", "worktree": str(fixture.root), "since": "2026-11-01T12:00:00+00:00"}
            _ = provider.write_text(json.dumps(record))
            before = provider.read_bytes()
            local = fixture.request()
            granted = only_admitted(fixture.server.handle_request(local))
            entered, finish, probed = threading.Event(), threading.Event(), threading.Event()
            read_started: list[float] = []
            evidence_key = fixture.server.host_evidence_key(request, assignment.destination)

            class FirstProbeWorker(service.HostEvidenceWorker):
                # A probe call past its limit ends as unreachable. The hang guard limit keeps this probe blocked until finish.
                def __init__(self, key: placement.HostEvidenceKey,
                             probe: Callable[[placement.HostEvidenceKey], placement.HostEvidence],
                             clock: service.Clock, wake: int, interval: float, *, timeout: float,
                             launch_gate: command_capture.CaptureLaunchGate | None = None) -> None:
                    del timeout
                    super().__init__(key, probe, clock, wake, interval, timeout=TEST_HANG_GUARD_SECS,
                                     launch_gate=launch_gate)

                @override
                def _probe(self, key: placement.HostEvidenceKey, subscription: object) -> bool:
                    if key == evidence_key and entered.is_set():
                        return False
                    try:
                        return super()._probe(key, subscription)
                    finally:
                        if key == evidence_key and entered.is_set():
                            probed.set()

            def blocked_probe(key: placement.HostEvidenceKey) -> placement.HostEvidence:
                read_started.append(fixture.clock.now())
                entered.set()
                _ = finish.wait()
                return placement.FreshHostEvidence(key, fixture.clock.now(), "late-generation", placement.AllowedHost())

            fixture.server.host_probe = blocked_probe
            fixture.clock.advance(0.09)
            self.assertIsInstance(fixture.server.host_evidence(evidence_key), placement.FreshHostEvidence)
            fixture.clock.advance(0.02)
            self.assertIsInstance(fixture.server.host_evidence(evidence_key), placement.StaleHostEvidence)
            waiter = placement_request(fixture)
            with (ThreadPoolExecutor(max_workers=1) as workers,
                  mock.patch.object(service, "HostEvidenceWorker", FirstProbeWorker)):
                try:
                    probe_guard = LauncherHangGuard("Remote evidence probe start")
                    reply, = probe_guard.result(workers.submit(fixture.connect(waiter).replies))
                    self.assertIsInstance(reply, wire.PlacementWait)
                    probe_guard.event(entered)
                    fixture.allow_next_start()
                    for operation in (wire.ViewRequest(), wire.ReleaseRequest("release-local", granted.reservation, 0),
                                      fixture.request()):
                        reply_guard = LauncherHangGuard(f"{type(operation).__name__} while remote evidence is blocked")
                        replies = reply_guard.result(workers.submit(fixture.connect(operation).replies))
                        self.assertTrue(replies)
                        self.assertIsInstance(replies[-1], wire.ViewReply if isinstance(operation, wire.ViewRequest)
                                              else wire.Ok if isinstance(operation, wire.ReleaseRequest) else wire.Admitted)
                    self.assertIsInstance(fixture.server.host_evidence(evidence_key), placement.StaleHostEvidence)
                    self.assertEqual(provider.read_bytes(), before)
                    self.assertEqual([item.record["claim_id"] for item in mac_test.live_claims(paths)], [claim.claim_id])
                    self.assertEqual(assignment_for(fixture, request), assignment)
                finally:
                    fixture.clock.advance(1)
                    finish.set()
                    reader = fixture.server.host_readers.get(evidence_key)
                    if reader is not None:
                        # A closed worker publishes no later reading, so the blocked probe ends first.
                        LauncherHangGuard("Remote evidence probe end").event(probed)
                        reader.close()
                        LauncherHangGuard("Remote evidence probe cleanup").join(reader.thread)
            assert reader is not None
            published = reader.latest
            assert isinstance(published, placement.FreshHostEvidence)
            self.assertEqual(published.generation, "late-generation")
            observed = fixture.server.host_evidence(evidence_key)
            self.assertIsInstance(observed, placement.StaleHostEvidence)
            self.assertLessEqual(observed.observed_at, read_started[0])


class LostMacPlacementTests(unittest.TestCase):
    def authorize_mac_child(self, fixture: PlacementFixture, request: wire.PlacementRequest
                            ) -> tuple[wire.FirstAuthorization, wire.Owner]:
        _ = publish_candidate(fixture, request)
        assignment = assignment_for(fixture, request)
        process = guest_gate(fixture, assignment)
        holder = placement.ClaimHolderIdentity(assignment.owner.host, process.pid, process.start_time)
        destination = assignment.destination
        claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
            "claim", assignment.episode, assignment.attempt)
        adopted = placement.AdoptedProviderClaim(claim, holder, assignment.session, destination.host,
                                                  "host-generation-a")
        _ = publish_candidate(fixture, request, claims=(adopted,))
        authorized, = fixture.server.handle_request(wire.ConsumePermission("launch", assignment, claim, holder=holder))
        assert isinstance(authorized, wire.FirstAuthorization), authorized
        return authorized, process

    def test_a_guest_answer_at_599_seconds_prevents_loss_at_600(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            outage = worker.guest_outage(FIXTURE_GUEST_ROUTE)
            assert outage is not None
            fixture.clock.advance(599)
            outage_read = worker.guest_outage_for

            def answer_after_read(saved: records.SavedPlacementAssignment) -> service.GuestProbeOutage | None:
                current = outage_read(saved)
                if current is outage:
                    _ = publish_candidate(fixture, request)
                    fixture.clock.advance(1)
                return current

            with mock.patch.object(worker, "guest_outage_for", side_effect=answer_after_read):
                _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.clock.monotonic(), outage.started_monotonic + 600)
            self.assertIsNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertEqual(fixture.server.assignments[attempt].state, placement.CurrentAssignment())

    def test_a_failed_guest_probe_command_answers_without_allowing_placement(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
            _ = fixture.server.handle_request(request)
            worker = fixture.server.host_readers[key].worker
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            self.assertIsNotNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))
            fixture.clock.advance(1)
            fixture.server.host_probe = fixture.read_host_evidence
            assert isinstance(worker, ManualEvidenceWorker)
            unknown = subprocess.CompletedProcess(("ssh",), 255, "", "Permission denied (publickey).")
            with mock.patch.object(mac_linux, "run_guest_ssh", return_value=unknown):
                self.assertEqual(worker.probe_next(), key)
            self.assertIsNotNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))
            fixture.clock.advance(1)
            response = subprocess.CompletedProcess(("ssh",), 127, "", "bwrap is absent from the guest PATH.")
            with mock.patch.object(mac_linux, "run_guest_ssh", return_value=response) as ssh:
                self.assertEqual(worker.probe_next(), key)
            ssh.assert_called_once()
            evidence = worker.evidence(key)
            assert isinstance(evidence, placement.FreshHostEvidence), evidence
            self.assertEqual(evidence.eligibility, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            self.assertTrue(evidence.probe_answered)
            self.assertIsNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))

    def test_a_probe_for_another_guest_cannot_close_the_saved_attempt(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven"),
              mock.patch.object(mac_linux, "read_guest_main",
                                side_effect=mac_linux.GuestConnectionFailed("The guest did not answer")) as probe):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
            settings = fixture.root / "mac_linux.conf"
            _ = settings.write_text(settings.read_text().replace("fixture-guest", "other-guest"))

            fixture.server.host_probe = fixture.read_host_evidence
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            fixture.clock.advance(600)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertIsNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))
            probe.assert_not_called()

    def test_a_guest_answer_after_a_wall_clock_step_prevents_loss(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven"),
              mock.patch.object(mac_linux, "read_guest_main",
                                side_effect=[mac_linux.GuestConnectionFailed("The guest did not answer"),
                                             mac_linux.EmptyGuestMain()]) as probe):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
            fixture.server.host_probe = fixture.read_host_evidence
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            outage = worker.guest_outage(FIXTURE_GUEST_ROUTE)
            assert outage is not None

            fixture.clock.advance(599)
            fixture.clock.epoch -= 601
            self.assertLess(fixture.clock.now(), outage.fence.reported_at)
            self.assertEqual(worker.probe_next(), key)
            self.assertEqual(probe.call_count, 2)
            fixture.clock.advance(1)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertIsNone(worker.guest_outage(FIXTURE_GUEST_ROUTE))

    def test_a_probe_through_another_mac_cannot_close_the_saved_attempt(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven"),
              mock.patch.object(mac_linux, "read_guest_main",
                                side_effect=mac_linux.GuestConnectionFailed("The guest did not answer")) as probe):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
            settings = fixture.root / "mac_linux.conf"
            _ = settings.write_text(settings.read_text().replace("fixture-mac", "other-mac"))
            fixture.server.host_probe = fixture.read_host_evidence
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            probe.assert_called_once()
            fixture.clock.advance(600)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertEqual(fixture.server.assignments[attempt].state, placement.CurrentAssignment())
            self.assertIsInstance(fixture.server.assignments[attempt].terminal_report, placement.NoTerminalReport)

    def test_after_replacement_and_restart_the_saved_guest_attempt_probes_without_a_request(self) -> None:
        from scripts.build_queue.test_place_take import UNIT, JOB, place_rules, run_since

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven"),
              mock.patch.object(mac_linux, "read_guest_main",
                                side_effect=mac_linux.GuestConnectionFailed("The guest did not answer")) as guest_probe):
            place_rules(fixture)
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = mac_linux_fixture(fixture)
            request = replace(request, identity=replace(request.identity, unit=UNIT, job=StepJob(JOB)))
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            self.assertIsInstance(authorized, wire.FirstAuthorization)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            assert isinstance(request.run, wire.RunIdentity)
            fixture.end_run(request.run)

            fixture.clock.advance(10)
            new = replace(placement_request(fixture), constraints=request.constraints)
            new = replace(new, identity=replace(new.identity, unit=UNIT, job=StepJob(JOB)))
            self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
            assert isinstance(new.run, wire.RunIdentity)
            self.assertEqual(run_since(fixture, new.run), request.since)
            state = admission_state.read_state(fixture.state_dir)
            _ = state.placement_requests.pop(request.episode, None)
            _ = (fixture.state_dir / "state.json").write_text(wire.encode_record(state))
            fixture.restart()
            self.assertNotIn(request.episode, fixture.server.placement_requests)
            fixture.server.host_probe = fixture.read_host_evidence
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            key = fixture.server.settlement_host_keys[attempt]
            self.assertNotIn(key, fixture.server.host_requests)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            guest_probe.assert_called_once()
            outage = worker.guest_outage(FIXTURE_GUEST_ROUTE)
            assert outage is not None

            fixture.clock.advance(600)
            _ = fixture.run_pass()
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            self.assertEqual(fixture.server.assignments[attempt].terminal_report, placement.TerminalAttemptReport(
                placement.AttemptLost(placement.MacOutage.GUEST_END_UNPROVEN, outage.fence.reported_at),
                placement.DispatchPathSettled(), fixture.clock.now()))

    def test_a_new_run_takes_the_place_of_a_dead_run_with_an_open_guest_attempt(self) -> None:
        from scripts.build_queue.test_place_take import UNIT, JOB, place_rules, run_since

        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            place_rules(fixture)
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            request = replace(request, identity=replace(request.identity, unit=UNIT, job=StepJob(JOB)))
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            self.assertIsInstance(consume_guest_permission(fixture, guest, holder, proof_required=True)[0],
                                  wire.FirstAuthorization)
            assert isinstance(request.run, wire.RunIdentity)
            fixture.end_run(request.run)

            fixture.clock.advance(10)
            new = mac_linux_and_natedev_request(fixture, natedev=False)
            new = replace(new, identity=replace(new.identity, unit=UNIT, job=StepJob(JOB)))
            _ = publish_candidate(fixture, new)
            self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply), reply
            waiter, = (step for step in reply.reading.view.waiting if step.pid == new.owner.pid)
            self.assertEqual(waiter.took_place, "failed")
            assert isinstance(new.run, wire.RunIdentity)
            self.assertEqual(run_since(fixture, new.run), request.since)

    def test_guest_end_proof_keeps_the_attempt_open_for_a_late_verdict(self) -> None:
        settle = mock.Mock(return_value=placement.Pending("guest end unproven"))
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "mac_linux_provider", return_value=mock.Mock(settlement=settle))):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            authorized, = consume_guest_permission(fixture, assignment, holder)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            fixture.end_owner(holder)
            attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)

            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = fixture.run_pass()
            settle.return_value = placement.Settled()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), attempt)
            self.assertIsInstance(fixture.server.assignments[attempt].terminal_report, placement.NoTerminalReport)

            outcome = placement.AttemptCompleted(1)
            verdict = wire.ExecutionReport("late-verdict", assignment, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the guest start report is missing", fixture.clock.now()),
                outcome, placement.DispatchPathSettled())
            _ = fixture.server.handle_request(verdict)
            _ = fixture.run_pass()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            saved = fixture.server.assignments[attempt]
            self.assertEqual(saved.state, placement.ClosedAssignment("completed"))
            assert isinstance(saved.terminal_report, placement.TerminalAttemptReport)
            self.assertEqual(saved.terminal_report.outcome, outcome)

    def test_guest_end_proof_after_resubmit_keeps_the_attempt_open_for_a_verdict(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            authorized, = consume_guest_permission(fixture, assignment, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            fixture.end_owner(holder)
            attempt = execution_identity.attempt_key(assignment.episode, assignment.attempt)

            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            pending = fixture.server.assignments[attempt].terminal_report
            assert isinstance(pending, placement.TerminalAttemptReport), pending
            self.assertEqual(pending.outcome, admission_state.GUEST_SETTLEMENT_REQUESTED)
            write_guest_proof(fixture, authorized.claim, result="proven", detail="The guest confirmed the run ended")
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), attempt)
            self.assertEqual(fixture.server.assignments[attempt].terminal_report, pending)

            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[attempt].terminal_report, pending)
            outcome = placement.AttemptCompleted(1)
            verdict = wire.ExecutionReport("late-verdict", assignment, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the guest start report is missing", fixture.clock.now()),
                outcome, placement.DispatchPathSettled())
            accepted, = fixture.server.handle_request(verdict)
            assert isinstance(accepted, wire.DispatchStatus), accepted
            self.assertEqual(accepted.reason, "")
            _ = fixture.run_pass()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            saved = fixture.server.assignments[attempt]
            self.assertEqual(saved.state, placement.ClosedAssignment("completed"))
            assert isinstance(saved.terminal_report, placement.TerminalAttemptReport), saved
            self.assertEqual(saved.terminal_report.outcome, outcome)

    def test_guest_loss_can_follow_an_expired_unproven_settlement_request(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            holder = guest_gate(fixture, assignment)
            authorized, = consume_guest_permission(fixture, assignment, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.end_owner(holder)
            self.assertIsInstance(fixture.server.handle_request(wire.SettlementRequest(assignment))[0], wire.Ok)

            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            pending = fixture.server.assignments[key].terminal_report
            assert isinstance(pending, placement.TerminalAttemptReport)
            self.assertEqual(pending.outcome, admission_state.GUEST_SETTLEMENT_REQUESTED)

            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus), closed
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            replacement = assignment_for(fixture, request)
            self.assertNotEqual(replacement.attempt, assignment.attempt)
            self.assertIsInstance(consume_guest_permission(fixture, replacement, guest_gate(fixture, replacement))[0],
                                  wire.FirstAuthorization)

    def test_a_guest_outage_frees_the_slot_after_the_dead_coordinator_wait(self) -> None:
        limit = 600
        settings = mac_linux.GuestSettings(("fixture-mac", "fixture-guest"), "fixture", 8, 7200, limit,
                                           connect_attempt_limit=3)
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "read_settings", return_value=settings),
              mock.patch.object(mac_linux, "read_guest_main",
                                side_effect=mac_linux.GuestConnectionFailed("The guest did not answer")),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            _ = write_config_fixture(fixture.root / "build_targets.conf", f"unreachable_wait_seconds={limit}\n")
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))

            claim = authorized.claim
            paths = claim_state.StatePaths(mac_linux_end_proof_journal().parent, "mac-linux", platform="linux")
            pending = claim_state.pending_start_path(paths,
                claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.touch()
            fixture.server.host_probe = fixture.read_host_evidence
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            fixture.clock.advance(1)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()

            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            fixture.clock.advance(limit - 1)
            fixture.restart()
            fixture.server.host_probe = fixture.read_host_evidence
            fixture.clock.advance(1)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            outage_since = fixture.clock.now()
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()

            fixture.clock.advance(limit - 1)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            fixture.clock.advance(1)
            _ = fixture.run_pass()
            saved = fixture.server.assignments[attempt]
            self.assertEqual(saved.state, placement.ClosedAssignment("lost"))
            self.assertEqual(saved.terminal_report, placement.TerminalAttemptReport(
                placement.AttemptLost(placement.MacOutage.GUEST_END_UNPROVEN, outage_since),
                placement.DispatchPathSettled(), fixture.clock.now()))
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            self.assertTrue(pending.is_file())

    def test_a_dead_guest_coordinator_keeps_its_verdict_past_the_outage_deadline(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven")):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            outcome = placement.AttemptCompleted(1)
            verdict = wire.ExecutionReport("verdict", guest, authorized.claim,
                execution_identity.ExecutionEvidenceUnavailable("the start report is missing", fixture.clock.now()),
                outcome, placement.DispatchPathSettled())
            accepted, = fixture.server.handle_request(verdict)
            assert isinstance(accepted, wire.DispatchStatus), accepted
            self.assertEqual(accepted.reason, "")
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))

            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)
            pending = fixture.server.assignments[attempt].terminal_report
            assert isinstance(pending, placement.TerminalAttemptReport), pending
            self.assertEqual(pending.outcome, outcome)
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)

            write_guest_proof(fixture, authorized.claim, result="proven", detail="The guest confirmed the run ended")
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            saved = fixture.server.assignments[attempt]
            self.assertEqual(saved.state, placement.ClosedAssignment("completed"))
            self.assertEqual(saved.retry, placement.DoNotRetry("command result is final"))
            self.assertEqual(saved.terminal_report, replace(pending, path=placement.DispatchPathSettled()))
            self.assertNotIn(guest.episode, fixture.server.current_assignments)

    def test_a_guest_answer_during_the_wait_leaves_closure_to_settlement(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(mac_linux, "reconcile_unproven") as reconcile):
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            key = publish_candidate(fixture, request).key
            guest = assignment_for(fixture, request)
            holder = guest_gate(fixture, guest)
            authorized, = consume_guest_permission(fixture, guest, holder, proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            write_guest_launch(fixture, authorized.claim, holder)
            fixture.end_owner(holder)
            fixture.end_owner(wire.Owner(guest.owner.pid, guest.owner.start_time))
            attempt = execution_identity.attempt_key(guest.episode, guest.attempt)

            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            _ = fixture.run_pass()
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()

            limit = memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS
            fixture.clock.advance(limit / 2)
            self.assertTrue(publish_candidate(fixture, request).probe_answered)
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            reconcile.assert_called_with(guest.episode, int(guest.attempt, 16))
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)

            fixture.clock.advance(limit / 2 + 1)
            _ = publish_candidate(fixture, request, placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.current_assignments.get(guest.episode), attempt)
            self.assertEqual(fixture.server.mac_outages, {})

            write_guest_proof(fixture, authorized.claim, result="proven", detail="The guest confirmed the run ended")
            self.assertEqual(worker.probe_next(), key)
            _ = fixture.run_pass()
            self.assertNotIn(guest.episode, fixture.server.current_assignments)
            self.assertIsInstance(fixture.server.assignments[attempt].state, placement.ClosedAssignment)
            self.assertEqual(fixture.server.mac_outages, {})

    def test_a_replacement_decline_returns_without_the_lost_run_pin(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            fixture.hold_starts()
            now = fixture.clock.now()
            first = placement_request(fixture, since=now - 2, session=OwningSession("first-launch"))
            first = replace(first, constraints=replace(first.constraints,
                candidates=(*first.constraints.candidates, local_candidate(fixture))))
            # Two runs hold the Mac at once only in separate repositories (List 519).
            second = placement_request(fixture, since=now - 1, session=OwningSession("second-launch"),
                                       scope=RepositoryScope("other"))
            first_auth = authorize_mac(fixture, first)
            fixture.clock.advance(1)
            second_auth = authorize_mac(fixture, second)
            outage_since = fixture.clock.now()
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            older = replace(local_cargo_request(fixture), since=now - 3)
            self.assertIsInstance(fixture.server.handle_request(older)[0], wire.PlacementWait)
            closed, = fixture.server.handle_request(mac_outage_report(first_auth, outage_since))
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, first)
            replacement = assignment_for(fixture, first)
            self.assertNotEqual(replacement.attempt, first_auth.assignment.attempt)
            declined, = fixture.server.handle_request(wire.ClaimFailure("no-tests", replacement, "no_tests"))
            assert isinstance(declined, wire.DispatchStatus)
            self.assertEqual(declined.state, placement.ClosedAssignment("no_tests"))
            closed, = fixture.server.handle_request(mac_outage_report(second_auth, outage_since))
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            _ = fixture.run_pass()
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            self.assertEqual([row.pid for row in view.reading.view.waiting],
                             [second.owner.pid, older.owner.pid, first.owner.pid])

    def test_an_unused_mac_offer_skips_the_claim_release_liveness_check(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            offer = assignment_for(fixture, request)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            with mock.patch.object(fixture.server, "_placement_owner_live") as owner_live:
                status, = fixture.server.handle_request(status_wire.PlacementStatusRequest(offer.episode, offer.attempt))
            assert isinstance(status, status_wire.PlacementStatusReply)
            assert isinstance(status.status, status_wire.KnownPlacementStatus)
            self.assertEqual(status.status.state, placement.CurrentAssignment())
            owner_live.assert_not_called()

    def test_manual_mac_waits_until_a_probe_answers_after_loss(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, command_kind="run",
                selection=placement.MacOnlyHost()))
            authorized = authorize_mac(fixture, request)
            report = mac_outage_report(authorized, fixture.clock.now())

            fixture.server.host_probe = fixture.read_host_evidence
            _ = write_config_fixture(conf.path("build_targets"), "enabled.mac=off\n")
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = fixture.run_pass()
            destination = authorized.assignment.destination
            key = fixture.server.host_evidence_key(request, destination)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            answer = offload.MacHostProbeSnapshot(offload.ProbeSnapshot(1000, "fixture-mac"), {})
            with mock.patch.object(offload, "probe_mac_host", return_value=answer) as probe:
                worker.probe_mac(key)
                probe.assert_not_called()
                self.assertIsInstance(fixture.server.host_evidence(key), placement.FreshHostEvidence)
                _ = fixture.server.handle_request(report)
                fixture.clock.advance(1)
                _ = fixture.run_pass()
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility,
                                 placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))

                _ = write_config_fixture(conf.path("build_targets"), "enabled.mac=on\n")
                fixture.clock.advance(1)
                _ = fixture.run_pass()
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
                key = fixture.server.host_evidence_key(request, destination)
                worker = fixture.server.host_readers[key].worker
                assert isinstance(worker, ManualEvidenceWorker)
                start_thread = threading.Thread.start

                def start_probe_thread(thread: threading.Thread) -> None:
                    if thread.name != "mac-berth-install":
                        start_thread(thread)

                with mock.patch.object(offload, "refresh_cargo_berth", return_value=""):
                    with mock.patch.object(threading.Thread, "start", start_probe_thread):
                        worker.probe_mac(key)
                        installing = fixture.server.mac_berth_install
                        assert installing is not None
                    probe.assert_called_once()
                    installing.thread.run()
                worker.probe_mac(key)
                _ = fixture.run_pass()
                replacement = assignment_for(fixture, request)
                self.assertEqual(replacement.destination, destination)
                self.assertNotEqual(replacement.attempt, authorized.assignment.attempt)

    def test_loss_report_restarts_the_attempt_before_the_claim_retires(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            request = placement_request(fixture, since=fixture.clock.now() - 1)
            authorized, process = self.authorize_mac_child(fixture, request)
            assignment = authorized.assignment
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.end_owner(process)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = fixture.run_pass()
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())

            older = replace(local_cargo_request(fixture), since=request.since - 1)
            fixture.hold_starts()
            self.assertIsInstance(fixture.server.handle_request(older)[0], wire.PlacementWait)
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus), closed
            self.assertEqual(closed.reason, "")
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("lost"))
            terminal = fixture.server.assignments[key].terminal_report
            assert isinstance(terminal, placement.TerminalAttemptReport)
            self.assertEqual(terminal.outcome, report.outcome)
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual((waiting.position, waiting.since), (1, request.since))
            self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))

    def test_loss_report_refuses_an_attempt_closed_by_inference(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            authorized_request = placement_request(fixture)
            authorized, process = self.authorize_mac_child(fixture, authorized_request)
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.end_owner(process)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            _ = publish_candidate(fixture, authorized_request, placement.TemporaryExclusion("unreachable"))
            _ = fixture.server.handle_request(authorized_request)
            assignment = authorized.assignment
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            saved = fixture.server.assignments[key]
            self.assertEqual(saved.state, placement.ClosedAssignment("lost"))

            refused, = fixture.server.handle_request(report)
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertEqual(refused.reason, "the attempt is no longer current")
            self.assertEqual(fixture.server.assignments[key], saved)
            self.assertEqual(fixture.server.mac_outages, {})

    def test_nonzero_mac_completion_survives_a_pass_after_claim_release(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = placement_request(fixture)
            authorized, process = self.authorize_mac_child(fixture, request)
            assignment = authorized.assignment
            fixture.end_owner(process)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            _ = fixture.run_pass()

            outcome = placement.AttemptCompleted(1)
            execution = execution_identity.ProcessExecution(assignment.destination.host, "host-generation-a", 700001, "start")
            report = wire.ExecutionReport("completed", assignment, authorized.claim,
                execution_identity.ObservedExecution(execution), outcome, placement.DispatchPathSettled())
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus), closed
            self.assertEqual(closed.state, placement.ClosedAssignment("completed"))
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            terminal = fixture.server.assignments[key].terminal_report
            assert isinstance(terminal, placement.TerminalAttemptReport)
            self.assertEqual(terminal.outcome, outcome)
            _ = fixture.run_pass()
            self.assertNotIn(request.episode, fixture.server.current_assignments)
            self.assertEqual(len(fixture.server.assignments), 1)

    def test_mac_outage_forces_a_probe_with_offload_off(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            request = placement_request(fixture)
            request = replace(request, constraints=replace(request.constraints, command_kind="run",
                selection=placement.MacOnlyHost()))
            authorized = authorize_mac(fixture, request)
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus), closed
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            self.assertEqual(closed.reason, "")

            fixture.server.host_probe = fixture.read_host_evidence
            _ = write_config_fixture(conf.path("build_targets"), "enabled.mac=off\n")
            fixture.clock.advance(1)
            self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            destination = authorized.assignment.destination
            key = fixture.server.host_evidence_key(request, destination)
            worker = fixture.server.host_readers[key].worker
            assert isinstance(worker, ManualEvidenceWorker)
            with (mock.patch.object(offload, "probe_mac_host", return_value=offload.UnavailableProbe()) as probe,
                  mock.patch.object(offload, "write_backoff")):
                worker.probe_mac(key)
                probe.assert_called_once()
                _ = fixture.run_pass()
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.eligibility[0].eligibility,
                                 placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))

            fixture.clock.advance(1)
            answer = offload.MacHostProbeSnapshot(offload.ProbeSnapshot(1000, "fixture-mac"), {})
            with mock.patch.object(offload, "probe_mac_host", return_value=answer) as probe:
                worker.probe_mac(key)
                probe.assert_called_once()
                _ = fixture.run_pass()
                replacement = assignment_for(fixture, request)
                self.assertEqual(replacement.destination, destination)
                self.assertNotEqual(replacement.attempt, authorized.assignment.attempt)

    def test_loss_report_removes_the_running_row_with_a_cached_claim(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            request = placement_request(fixture)
            authorized = authorize_mac(fixture, request)
            assignment = authorized.assignment
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            claim = placement.AdoptedProviderClaim(authorized.claim, coordinator_holder(assignment),
                assignment.session, assignment.destination.host, "host-generation-a")
            evidence = publish_candidate(fixture, request, claims=(claim,))
            _ = fixture.run_pass()
            before, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(before, wire.ViewReply)
            label = f"{assignment.episode}/{assignment.attempt}"
            self.assertIn(label, [row.mac_placement for row in before.reading.view.running])

            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            self.assertEqual(fixture.server.host_evidence(evidence.key), evidence)
            after, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(after, wire.ViewReply)
            self.assertNotIn(label, [row.mac_placement for row in after.reading.view.running])
            _ = fixture.run_pass()
            refreshed, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(refreshed, wire.ViewReply)
            self.assertNotIn(label, [row.mac_placement for row in refreshed.reading.view.running])

    def test_lost_guest_waits_for_the_deadline_then_restarts_on_natedev(self) -> None:
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            request = mac_linux_and_natedev_request(fixture)
            request = replace(request, since=fixture.clock.now() - 90, prerequisite=placement.TokenNotRequired())
            fixture.hold_starts()
            _ = publish_candidate(fixture, request)
            guest = assignment_for(fixture, request)
            authorized, = consume_guest_permission(fixture, guest, guest_gate(fixture, guest), proof_required=True)
            assert isinstance(authorized, wire.FirstAuthorization), authorized
            outage_since = fixture.clock.now()
            report = mac_outage_report(authorized, outage_since)
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS - 1)
            early, = fixture.server.handle_request(report)
            assert isinstance(early, wire.DispatchStatus)
            self.assertIn("wait has not expired", early.reason)
            self.assertEqual(early.state, placement.CurrentAssignment())
            self.assertIn(request.episode, fixture.server.current_assignments)

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, request)
            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual(waiting.since, request.since)
            self.assertEqual(waiting.eligibility[0].eligibility, placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            self.assertNotIn("mac-linux", [step.assignment_target for step in view.reading.view.running])
            assert isinstance(waiting.wait, wire.Wait), waiting
            with redirect_stderr(io.StringIO()) as output:
                client.WaitOutput()(waiting.wait, since=waiting.since)
            from scripts.lib.user_zone import user_zone

            expected = datetime.fromtimestamp(request.since, user_zone()).strftime("%H:%M %Z")
            self.assertIn("waiting for memory since " + expected, output.getvalue())

            fixture.free(60 * GIB)
            write_pressure_reading(fixture.root / "pressure")
            _ = fixture.run_pass()
            replacement, = fixture.server.handle_request(request)
            assert isinstance(replacement, wire.LocalPlacementGranted), replacement
            self.assertEqual(replacement.assignment.destination.target, "natedev")
            self.assertEqual(replacement.assignment.episode, guest.episode)
            self.assertEqual(replacement.assignment.source_key, guest.source_key)
            self.assertNotEqual(replacement.assignment.attempt, guest.attempt)
            late, = fixture.server.handle_request(report)
            assert isinstance(late, wire.DispatchStatus)
            self.assertIn("no longer current", late.reason)
            self.assertEqual(fixture.server.placement_requests[request.episode].constraints, request.constraints)
            key = execution_identity.attempt_key(guest.episode, guest.attempt)
            assert isinstance(report.outcome, placement.AttemptLost)
            self.assertEqual(fixture.server.assignments[key].terminal_report,
                placement.TerminalAttemptReport(report.outcome, placement.DispatchPathSettled(),
                                                outage_since + memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS))
            other = mac_linux_and_natedev_request(fixture, natedev=False)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, other)
            next_guest = assignment_for(fixture, other)
            self.assertIsInstance(consume_guest_permission(fixture, next_guest, guest_gate(fixture, next_guest))[0],
                                  wire.FirstAuthorization)

    def test_lost_runs_keep_authorization_order_ahead_of_head_moves(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            fixture.hold_starts()
            now = fixture.clock.now()
            first = placement_request(fixture, since=now - 1, session=OwningSession("first-launch"))
            # Two runs hold the Mac at once only in separate repositories (List 519).
            second = placement_request(fixture, since=now - 2, session=OwningSession("second-launch"),
                                       scope=RepositoryScope("other"))
            first_auth = authorize_mac(fixture, first)
            fixture.clock.advance(1)
            second_auth = authorize_mac(fixture, second)
            self.assertEqual([place.move_id for place in fixture.server.places.values()], ["", ""])
            outage_since = fixture.clock.now()
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            older = local_cargo_request(fixture)
            older = replace(older, since=now - 3)
            moved = local_cargo_request(fixture)
            for request in (older, moved):
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.PlacementWait)
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            line = view.reading.view.move_line
            assert isinstance(line, records.QueueMoveLine)
            initial_move = wire.QueueMoveRequest("before-loss", line.members[-1].row_id,
                                                 line.revision, wire.QueueHeadDrop())
            self.assertIsInstance(fixture.server.handle_request(initial_move)[0], wire.QueueMoved)

            for auth in (second_auth, first_auth):
                status, = fixture.server.handle_request(mac_outage_report(auth, outage_since))
                assert isinstance(status, wire.DispatchStatus)
                self.assertEqual(status.state, placement.ClosedAssignment("lost"))
            _ = fixture.run_pass()
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            self.assertEqual([row.pid for row in view.reading.view.waiting],
                             [first.owner.pid, second.owner.pid, moved.owner.pid, older.owner.pid])
            line = view.reading.view.move_line
            assert isinstance(line, records.QueueMoveLine)
            later_move = wire.QueueMoveRequest("after-loss", line.members[-1].row_id,
                                               line.revision, wire.QueueHeadDrop())
            result, = fixture.server.handle_request(later_move)
            assert isinstance(result, wire.QueueMoved), result
            self.assertEqual(result.new_place, 3)
            self.assertEqual([item.row_id for item in result.line.members],
                [line.members[index].row_id for index in (0, 1, 3, 2)])

    def test_an_outage_revokes_an_unused_mac_offer(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            running = placement_request(fixture)
            authorized = authorize_mac(fixture, running)
            outage_since = fixture.clock.now()
            fixture.clock.advance(memory_test_support.UNREACHABLE_WAIT_FIXTURE_SECONDS)
            # The running repository stays held, so the offer goes to another repository (List 519).
            waiting = placement_request(fixture, session=OwningSession("unused-offer"), scope=RepositoryScope("other"))
            _ = publish_candidate(fixture, waiting)
            offer = assignment_for(fixture, waiting)
            claim = adopt_assignment(fixture, waiting, offer)

            closed, = fixture.server.handle_request(mac_outage_report(authorized, outage_since))
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            refused, = fixture.server.handle_request(consume_permission("stale-offer", offer, claim))
            assert isinstance(refused, wire.DispatchStatus), refused
            self.assertEqual(refused.state, placement.ClosedAssignment(placement.MAC_OUTAGE_WAIT))


@dataclass(frozen=True)
class MacOrder:
    """An older request with expired evidence and a younger request with a free reading."""

    older: wire.PlacementRequest
    younger: wire.PlacementRequest
    older_key: placement.HostEvidenceKey
    younger_key: placement.HostEvidenceKey
    worker: ManualEvidenceWorker


# The Mac hold lasts one waiting pass plus one probe time limit.
HOLD_SECONDS = 1 + 5


MacProbeAnswer = Literal["busy", "blocked", "backoff", "unreachable", "free", "off", "state"]


class MacProbeFixture(PlacementFixture):
    """Run the provider reader with private Mac capacity and SSH replies."""

    def __init__(self) -> None:
        self.answers: dict[placement.SubmittingSession, MacProbeAnswer] = {}
        super().__init__()

    @override
    def read_provider(self, key: placement.HostEvidenceKey) -> placement.HostEvidence:
        if key.destination.provider != "mac":
            return super().read_provider(key)
        answer = self.answers[key.session]
        capacity = answer if answer in ("busy", "blocked", "backoff", "state") else "free"
        probe = offload.UNAVAILABLE_PROBE if answer == "unreachable" else offload.ProbeSnapshot(100, "fixture")
        identity = claim_state.MacMirrorIdentity(HANA_REPOSITORY, "hana", "hana.json", "hana")
        policy = (mock.patch.object(eligibility, "mac_step_eligibility", return_value=eligibility.IneligibleMacStep("off"))
                  if answer == "off" else nullcontext())
        if "blocked" in self.answers.values():
            write_mac_block("younger")
        else:
            claim_state.state_paths().block.unlink(missing_ok=True)
        with (policy, mock.patch.object(claim_state, "mac_repository_identity", return_value=identity),
              mock.patch.object(mac_test, "free_now", return_value=capacity),
              mock.patch.object(offload, "probe_mac", return_value=probe),
              mock.patch.object(offload, "write_backoff")):
            evidence = self.read_host_evidence(key)
        if not isinstance(evidence, placement.FreshHostEvidence):
            return evidence
        return replace(evidence, probe_answered=answer not in ("backoff", "unreachable"))


class MacOrderTests(unittest.TestCase):
    """Keep Mac placement in queue order as the readings change."""

    def queue_pair(self, fixture: PlacementFixture, *, mac_only: bool = True,
                   older_scope: claim_state.ClaimScope = FIXTURE_MAC_SCOPE,
                   younger_scope: claim_state.ClaimScope = FIXTURE_MAC_SCOPE
                   ) -> tuple[wire.PlacementRequest, wire.PlacementRequest]:
        older = placement_request(fixture, since=fixture.clock.now() - 60, scope=older_scope)
        constraints = older.constraints
        if mac_only:
            constraints = replace(constraints, selection=placement.MacOnlyHost())
        else:
            constraints = replace(constraints, candidates=(*constraints.candidates, local_candidate(fixture)))
        older = replace(older, constraints=constraints)
        self.assertIsInstance(fixture.connect(older).replies()[-1], wire.PlacementWait)
        younger = placement_request(fixture, session=OwningSession("younger-session"),
                                    since=fixture.clock.now() - 10, scope=younger_scope)
        self.assertIsInstance(fixture.connect(younger).replies()[-1], wire.PlacementWait)
        return older, younger

    def mac_order(self, fixture: PlacementFixture) -> MacOrder:
        fixture.configure(waiting_pass_seconds=1)
        _ = write_config_fixture(fixture.root / "mac_test.conf", "probe_timeout_s=5\n", template="mac_test")
        _ = fixture.run_pass()
        older, younger = self.queue_pair(fixture)
        older_key = self.provide(fixture, older, ALLOWED_HOST)
        worker = fixture.server.host_targets[("mac", "mac")]
        assert isinstance(worker, ManualEvidenceWorker)
        self.assertEqual(worker.probe_next(), older_key)
        fixture.clock.advance(HOLD_SECONDS + 1)
        younger_key = self.provide(fixture, younger, ALLOWED_HOST)
        self.assertEqual(worker.probe_next(), younger_key)
        _ = fixture.run_pass()
        self.assertEqual(self.assigned(fixture, older, younger), [])
        return MacOrder(older, younger, older_key, younger_key, worker)

    @staticmethod
    def provide(fixture: PlacementFixture, request: wire.PlacementRequest,
                eligibility: placement.HostEligibility) -> placement.HostEvidenceKey:
        """Set the Mac reading that the next probe of this request returns."""
        key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
        fixture.provider_evidence[key] = placement.FreshHostEvidence(
            key, fixture.clock.now(), "host-generation-a", eligibility)
        return key

    @staticmethod
    def assigned(fixture: PlacementFixture, *requests: wire.PlacementRequest) -> list[str]:
        return [request.episode for request in requests if request.episode in fixture.server.current_assignments]

    def submit_mac_request(self, fixture: MacProbeFixture, *, name: str, age: int,
                           answer: MacProbeAnswer, selection: placement.HostSelection,
                           route: target_config.StepRoute) -> wire.PlacementRequest:
        request = placement_request(fixture, session=OwningSession(name), since=fixture.clock.now() - age)
        request = replace(with_route_fields(request, route), constraints=replace(request.constraints, selection=selection))
        fixture.answers[request.constraints.session] = answer
        self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
        _ = fixture.run_pass()
        destination = request.constraints.candidates[0].destination
        key = fixture.server.host_evidence_key(request, destination)
        worker = fixture.server.host_targets[("mac", "mac")]
        assert isinstance(worker, ManualEvidenceWorker)
        self.assertEqual(worker.probe_next(), key)
        reading = fixture.server.host_evidence(key)
        assert isinstance(reading, placement.FreshHostEvidence), reading
        expected = ALLOWED_HOST if answer == "free" else placement.TemporaryExclusion(answer)
        self.assertEqual(reading.eligibility, expected)
        return request

    def configure_mac_probe(self, fixture: MacProbeFixture) -> None:
        fixture.enter_context(mock.patch.dict(os.environ, {
            "MAC_TEST_STATE_DIR": str(fixture.root / "mac-probe-state"),
        }))
        fixture.configure(waiting_pass_seconds=1)
        _ = write_config_fixture(fixture.root / "build_targets.conf",
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\nenabled.mac=on\n"
            + "lanes.mac.hana=1\nkind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(fixture.root / "mac_test.conf", "probe_timeout_s=5\n", template="mac_test")
        _ = fixture.run_pass()

    def probe_mac_order(self, fixture: MacProbeFixture, answer: MacProbeAnswer,
                        selection: placement.HostSelection, route: target_config.StepRoute) -> MacOrder:
        self.configure_mac_probe(fixture)
        older = self.submit_mac_request(fixture, name="older", age=60, answer=answer,
                                        selection=selection, route=route)
        fixture.clock.advance(1)
        younger = self.submit_mac_request(fixture, name="younger", age=10, answer="free",
                                          selection=placement.ConfiguredOrder(), route=ANY_ELIGIBLE_TARGET)
        _ = fixture.run_pass()
        worker = fixture.server.host_targets[("mac", "mac")]
        assert isinstance(worker, ManualEvidenceWorker)
        older_key = fixture.server.host_evidence_key(older, older.constraints.candidates[0].destination)
        younger_key = fixture.server.host_evidence_key(younger, younger.constraints.candidates[0].destination)
        return MacOrder(older, younger, older_key, younger_key, worker)

    def assert_probe_recovers_in_order(self, fixture: MacProbeFixture, order: MacOrder) -> None:
        self.assertEqual(self.assigned(fixture, order.older, order.younger), [])
        fixture.clock.advance(1)
        fixture.answers[order.older.constraints.session] = "free"
        self.assertEqual(order.worker.probe_next(), order.older_key)
        _ = fixture.run_pass()
        self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.older.episode])

    def test_waiting_mac_route_holds_its_place_during_a_temporary_exclusion(self) -> None:
        for answer in ("blocked", "backoff", "unreachable"):
            with (self.subTest(answer=answer), MacProbeFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                order = self.probe_mac_order(fixture, answer, placement.ConfiguredOrder(), target_config.MAC_ONLY)
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply), reply
                first, second = gate.numbered_waiting_view(reply.reading).view.waiting
                self.assertEqual((first.pid, first.route), (order.older.owner.pid, target_config.MAC_ONLY))
                self.assertEqual(second.pid, order.younger.owner.pid)
                self.assert_probe_recovers_in_order(fixture, order)

    def test_waiting_mac_pin_holds_its_place_during_a_block(self) -> None:
        # Only the queue's pinned host pins a waiting run; no caller route names the Mac (L2602 part a).
        for selection, route in ((placement.PinnedHost("mac"), ANY_ELIGIBLE_TARGET),):
            with (self.subTest(selection=selection, route=route), MacProbeFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                order = self.probe_mac_order(fixture, "blocked", selection, route)
                self.assert_probe_recovers_in_order(fixture, order)

    def test_mac_wait_releases_its_place_after_one_probe(self) -> None:
        for answer in ("blocked", "off", "state"):
            with (self.subTest(answer=answer), MacProbeFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                order = self.probe_mac_order(fixture, "blocked", placement.ConfiguredOrder(), target_config.MAC_ONLY)
                self.assertEqual(self.assigned(fixture, order.older, order.younger), [])
                fixture.clock.advance(1)
                fixture.answers[order.older.constraints.session] = answer
                self.assertEqual(order.worker.probe_next(), order.older_key)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.younger.episode])
                self.assertEqual(fixture.server.placement_holds, {})

        for answer in ("off", "state"):
            with (self.subTest(initial=answer), MacProbeFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                order = self.probe_mac_order(fixture, answer, placement.ConfiguredOrder(), target_config.MAC_ONLY)
                self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.younger.episode])
                self.assertEqual(fixture.server.placement_holds, {})
                reply, = fixture.server.handle_request(order.older)
                self.assertIsInstance(reply, wire.PlacementWait)

    def test_a_macos_step_keeps_its_place_after_a_lost_mac(self) -> None:
        for older_answer in ("unreachable", "free"):
            with (self.subTest(older_answer=older_answer), MacProbeFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                self.configure_mac_probe(fixture)
                fixture.server.mac_outages["mac"] = admission_state.MacOutageFence(fixture.clock.now())
                fixture.clock.advance(1)
                older = self.submit_mac_request(fixture, name="older", age=60, answer="unreachable",
                                                selection=placement.MacOnlyHost(), route=target_config.MAC_ONLY)
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(older)
                assert isinstance(reply, wire.PlacementWait), reply
                self.assertEqual(reply.wait, wire.PlacementResourceWait("mac", placement.MAC_OUTAGE_WAIT))
                fixture.answers[older.constraints.session] = older_answer
                fixture.clock.advance(1)
                younger = self.submit_mac_request(fixture, name="younger", age=10, answer="free",
                                                  selection=placement.ConfiguredOrder(), route=ANY_ELIGIBLE_TARGET)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [])
                self.assertTrue(fixture.server.mac_outages["mac"].recovery_observed)
                worker = fixture.server.host_targets[("mac", "mac")]
                assert isinstance(worker, ManualEvidenceWorker)
                fixture.clock.advance(1)
                _ = worker.probe_next()
                _ = fixture.run_pass()
                first = older if older_answer == "free" else younger
                self.assertEqual(self.assigned(fixture, older, younger), [first.episode])

    def test_a_mac_pin_waits_with_one_episode_line_until_the_mac_is_back(self) -> None:
        answers: tuple[MacProbeAnswer, ...] = ("unreachable", "backoff", "blocked")
        for answer in answers:
            for away in (25, 5 * 3600):
                with (self.subTest(answer=answer, away=away), MacProbeFixture() as fixture,
                      mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                    self.configure_mac_probe(fixture)
                    step = self.submit_mac_request(fixture, name="step", age=60, answer=answer,
                                                   selection=placement.PinnedHost("mac"), route=ANY_ELIGIBLE_TARGET)
                    key = fixture.server.host_evidence_key(step, step.constraints.candidates[0].destination)
                    worker = fixture.server.host_targets[("mac", "mac")]
                    assert isinstance(worker, ManualEvidenceWorker)
                    path = fixture.state_dir / "episodes" / step.episode
                    for elapsed in (0, away):
                        fixture.clock.advance(elapsed)
                        worker.probe_key(key)
                        _ = fixture.run_pass()
                        reply, = fixture.server.handle_request(step)
                        assert isinstance(reply, wire.PlacementWait), reply
                        self.assertEqual((reply.wait, reply.since),
                                         (wire.PlacementResourceWait("mac", answer), step.since))
                        self.assertEqual(path.read_text(), "waiting mac\n")
                    fixture.restart()
                    self.assertEqual(path.read_text(), "waiting mac\n")
                    fixture.answers[step.constraints.session] = "free"
                    claim_state.state_paths().block.unlink(missing_ok=True)
                    self.assertIsInstance(fixture.server.handle_request(step)[0], wire.PlacementWait)
                    _ = fixture.run_pass()
                    worker = fixture.server.host_targets[("mac", "mac")]
                    assert isinstance(worker, ManualEvidenceWorker)
                    worker.probe_key(key)
                    _ = fixture.run_pass()
                    self.assertEqual(self.assigned(fixture, step), [step.episode])
                    self.assertEqual(path.read_text(), "available mac mac\n")

    def test_explicit_mac_only_still_refuses_a_block_without_holding_the_mac(self) -> None:
        with MacProbeFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            order = self.probe_mac_order(fixture, "blocked", placement.MacOnlyHost(), target_config.MAC_ONLY)
            reply, = fixture.server.handle_request(order.older)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual(reply.retry, placement.DoNotRetry("blocked"))
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.younger.episode])
            self.assertEqual(fixture.server.placement_holds, {})

    def test_a_macos_step_waits_for_a_new_reading_after_the_block_ends(self) -> None:
        with MacProbeFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            self.configure_mac_probe(fixture)
            step = self.submit_mac_request(fixture, name="step", age=60, answer="free",
                                           selection=placement.MacOnlyHost(), route=target_config.MAC_ONLY)
            _ = fixture.run_pass()
            assignment = assignment_for(fixture, step)
            key = fixture.server.host_evidence_key(step, assignment.destination)
            worker = fixture.server.host_targets[("mac", "mac")]
            assert isinstance(worker, ManualEvidenceWorker)
            fixture.answers[step.constraints.session] = "blocked"
            fixture.clock.advance(1)
            worker.probe_key(key)
            refused, = fixture.server.handle_request(wire.ClaimFailure("block", assignment, "blocked"))
            self.assertIsInstance(refused, wire.DispatchStatus)

            claim_state.state_paths().block.unlink()
            reading = fixture.server.host_evidence(key)
            assert isinstance(reading, placement.FreshHostEvidence), reading
            self.assertEqual(reading.eligibility, placement.TemporaryExclusion("blocked"))
            reply, = fixture.server.handle_request(step)
            self.assertIsInstance(reply, wire.PlacementWait, reply)

            fixture.answers[step.constraints.session] = "free"
            fixture.clock.advance(1)
            worker.probe_key(key)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, step), [step.episode])

    def test_older_blocked_requests_do_not_alternate_mac_holds(self) -> None:
        self.assert_second_waiter_does_not_extend_the_hold("blocked")

    def test_an_off_answer_ends_the_hold_without_giving_it_to_the_second_waiter(self) -> None:
        self.assert_second_waiter_does_not_extend_the_hold("off")

    def assert_second_waiter_does_not_extend_the_hold(self, answer: MacProbeAnswer) -> None:
        with MacProbeFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            self.configure_mac_probe(fixture)
            # A busy waiter takes the Mac through the younger free reading, so the holds use unreachable waiters.
            first = self.submit_mac_request(fixture, name="older-a", age=60, answer="unreachable",
                                            selection=placement.ConfiguredOrder(), route=target_config.MAC_ONLY)
            second = self.submit_mac_request(fixture, name="older-b", age=59, answer="unreachable",
                                             selection=placement.ConfiguredOrder(), route=target_config.MAC_ONLY)
            fixture.clock.advance(1)
            younger = self.submit_mac_request(fixture, name="younger", age=10, answer="free",
                                              selection=placement.ConfiguredOrder(), route=ANY_ELIGIBLE_TARGET)
            _ = fixture.run_pass()
            self.assertEqual({episode for episode, _ in fixture.server.placement_holds}, {first.episode})
            worker = fixture.server.host_targets[("mac", "mac")]
            assert isinstance(worker, ManualEvidenceWorker)
            fixture.answers[first.constraints.session] = answer
            for request in (second, first, younger):
                fixture.clock.advance(1)
                key = fixture.server.host_evidence_key(request, request.constraints.candidates[0].destination)
                worker.probe_key(key)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, first, second, younger), [younger.episode])
            self.assertEqual(fixture.server.placement_holds, {})

    def test_older_blocked_mac_request_uses_the_free_probe_that_finishes_during_the_pass(self) -> None:
        with MacProbeFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            order = self.probe_mac_order(fixture, "blocked", placement.ConfiguredOrder(), target_config.MAC_ONLY)
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [])
            prepare = cast(Callable[[service.PlacementEvidenceKeys, int, int], dict[str, float]],
                           getattr(fixture.server, "_prepare_placements"))

            def finish_probe(keys: service.PlacementEvidenceKeys, hold_seconds: int,
                             slots_used: int) -> dict[str, float]:
                mac_busy_refusals = prepare(keys, hold_seconds, slots_used)
                candidate, = fixture.server.placement_eligibility[order.older.episode]
                self.assertEqual(candidate.eligibility, placement.TemporaryExclusion("blocked"))
                fixture.answers[order.older.constraints.session] = "free"
                self.assertEqual(order.worker.probe_next(), order.older_key)
                return mac_busy_refusals

            fixture.clock.advance(1)
            with mock.patch.object(fixture.server, "_prepare_placements", side_effect=finish_probe) as prepared:
                _ = fixture.run_pass()
            prepared.assert_called_once()
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.older.episode])

    def test_a_macos_step_uses_the_free_probe_that_finishes_during_the_pass_after_a_lost_mac(self) -> None:
        with MacProbeFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            self.configure_mac_probe(fixture)
            fixture.server.mac_outages["mac"] = admission_state.MacOutageFence(fixture.clock.now())
            fixture.clock.advance(1)
            older = self.submit_mac_request(fixture, name="older", age=60, answer="unreachable",
                                            selection=placement.MacOnlyHost(), route=target_config.MAC_ONLY)
            fixture.clock.advance(1)
            younger = self.submit_mac_request(fixture, name="younger", age=10, answer="free",
                                              selection=placement.ConfiguredOrder(), route=ANY_ELIGIBLE_TARGET)
            key = fixture.server.host_evidence_key(older, older.constraints.candidates[0].destination)
            worker = fixture.server.host_targets[("mac", "mac")]
            assert isinstance(worker, ManualEvidenceWorker)
            prepare = cast(Callable[[service.PlacementEvidenceKeys, int, int], dict[str, float]],
                           getattr(fixture.server, "_prepare_placements"))

            def finish_probe(keys: service.PlacementEvidenceKeys, hold_seconds: int,
                             slots_used: int) -> dict[str, float]:
                mac_busy_refusals = prepare(keys, hold_seconds, slots_used)
                candidate, = fixture.server.placement_eligibility[older.episode]
                self.assertEqual(candidate.eligibility, placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT))
                fixture.answers[older.constraints.session] = "free"
                worker.probe_key(key)
                return mac_busy_refusals

            fixture.clock.advance(1)
            with mock.patch.object(fixture.server, "_prepare_placements", side_effect=finish_probe) as prepared:
                _ = fixture.run_pass()
            prepared.assert_called_once()
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

    @staticmethod
    def write_mac_claim(fixture: PlacementFixture, assignment: placement.PlacementAssignment,
                        claim: placement.ProviderClaimReference, holder: placement.ClaimHolderIdentity,
                        *, copy: bool = False) -> None:
        scope = assignment.destination.scope
        assert isinstance(scope, RepositoryScope)
        paths = claim_state.state_paths(assignment.destination.target)
        path = mac_test.claim_path(paths, scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        record: claim_state.RemoteJobClaim = {
            "claim_id": claim.claim_id, "episode": claim.episode, "attempt": claim.attempt,
            "remote_host": assignment.destination.host, "submitting_session": "submitting-session",
            "pid": holder.pid, "proc_start": holder.start_time, "what": "hana",
            "worktree": str(fixture.root), "since": datetime.fromtimestamp(fixture.clock.now(), UTC).isoformat(),
            "repo_name": scope.name, "repo_key": scope.key,
        }
        if copy:
            record["copy"] = True
        mac_test.write_json(path, record)

    def consumed_hana_pair(self, fixture: PlacementFixture) -> tuple[
            wire.PlacementRequest, wire.PlacementRequest, placement.PlacementAssignment, placement.ProviderClaimReference]:
        scope = RepositoryScope("hana", HANA_REPOSITORY)
        older, younger = self.queue_pair(fixture, older_scope=scope, younger_scope=scope)
        _ = publish_candidate(fixture, older)
        assignment = assignment_for(fixture, older)
        claim = adopt_assignment(fixture, older, assignment)
        self.assertEqual(fixture.server.handle_request(consume_permission("consume-mac", assignment, claim)),
                         [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])
        return older, younger, assignment, claim

    def hana_pair_after_coordinator_exit(self, fixture: PlacementFixture) -> tuple[
            wire.PlacementRequest, wire.PlacementRequest, placement.PlacementAssignment]:
        older, younger, assignment, claim = self.consumed_hana_pair(fixture)
        key = fixture.server.current_assignments[older.episode]
        fixture.server.assignments[key] = replace(fixture.server.assignments[key],
            holder=placement.ClaimHolderUnconfirmed("not recorded"))
        identity = claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt)
        self.assertFalse(offload.pending_start_path(claim.target, identity).exists())

        fixture.clock.advance(1)
        evidence = publish_candidate(fixture, older)
        config = fixture.server.last_usable_configuration
        assert isinstance(config, records.MemoryConfig)
        fixture.clock.advance(config.waiting_pass_seconds + conf.read("mac_test").number("probe_timeout_s") + 1)
        self.assertIsInstance(fixture.server.host_evidence(evidence.key), placement.StaleHostEvidence)
        fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
        _ = publish_candidate(fixture, younger)
        return older, younger, assignment

    def write_kept_mac_claim(self, fixture: PlacementFixture, assignment: placement.PlacementAssignment,
                             claim: placement.ProviderClaimReference) -> str:
        process = fixture.proc.spawn()
        holder = placement.ClaimHolderIdentity(fixture.server.host, process.pid, process.start_time)
        key = fixture.server.current_assignments[assignment.episode]
        fixture.server.assignments[key] = replace(fixture.server.assignments[key], holder=holder)
        self.write_mac_claim(fixture, assignment, claim, holder)
        fixture.proc.kill(process)
        return key

    @staticmethod
    def write_pending_mac_start(claim: placement.ProviderClaimReference) -> Path:
        identity = claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt)
        pending = offload.pending_start_path(claim.target, identity)
        pending.parent.mkdir(parents=True, exist_ok=True)
        _ = pending.write_text("pending startup\n")
        return pending

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_first_rank_hana_step_takes_the_mac_hana_place_from_a_newer_lower_free_reading(self) -> None:
        with PlacementFixture() as fixture:
            order = self.mac_order(fixture)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, order.older, placement.TemporaryExclusion("busy"))
            fixture.server.publish_host_evidence(placement.HostEvidenceUnavailable(
                order.younger_key, fixture.clock.now(), "no reading"))
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [])
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, order.younger)
            with mock.patch.object(order.worker, "expedite", wraps=order.worker.expedite) as expedite:
                _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.older.episode])
            expedite.assert_not_called()
            self.assertEqual(fixture.server.placement_holds, {})

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_an_open_hana_assignment_holds_the_mac_in_the_next_pass(self) -> None:
        for consumed in (False, True):
            with self.subTest(consumed=consumed), PlacementFixture() as fixture:
                older, younger = self.queue_pair(fixture)
                _ = publish_candidate(fixture, older)
                younger_reading = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

                key = fixture.server.current_assignments[older.episode]
                assignment = fixture.server.assignments[key].assignment
                if consumed:
                    claim = adopt_assignment(fixture, older, assignment)
                    self.assertEqual(fixture.server.handle_request(consume_permission("consume-mac", assignment, claim)),
                                     [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])

                fixture.clock.advance(1)
                _ = fixture.run_pass()
                self.assertEqual(fixture.server.host_evidence(younger_reading.key), younger_reading)
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

                fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
                if consumed:
                    _ = publish_candidate(fixture, older, claims=())
                _ = fixture.run_pass()
                self.assertIsInstance(fixture.server.assignments[key].state, placement.ClosedAssignment)
                self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_listed_claim_blocks_the_next_grant_after_the_coordinator_exits(self) -> None:
        for start_pending in (False, True):
            with self.subTest(start_pending=start_pending), PlacementFixture() as fixture:
                older, younger, assignment, claim = self.consumed_hana_pair(fixture)
                key = fixture.server.current_assignments[older.episode]
                fixture.server.assignments[key] = replace(fixture.server.assignments[key],
                    holder=placement.ClaimHolderUnconfirmed("not recorded"))
                if start_pending:
                    _ = self.write_pending_mac_start(claim)
                fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
                fixture.clock.advance(1)
                adopted = placement.AdoptedProviderClaim(claim, coordinator_holder(assignment), assignment.session,
                                                         assignment.destination.host, "host-generation-a")
                _ = publish_candidate(fixture, older, claims=(adopted,))
                _ = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_stale_mac_evidence_blocks_the_next_hana_grant_after_the_coordinator_exits(self) -> None:
        with PlacementFixture() as fixture:
            older, younger, assignment = self.hana_pair_after_coordinator_exit(fixture)
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(status_wire.PlacementStatusRequest(
                assignment.episode, assignment.attempt))
            assert isinstance(reply, status_wire.PlacementStatusReply)
            assert isinstance(reply.status, status_wire.KnownPlacementStatus)
            self.assertEqual(reply.status.state, placement.CurrentAssignment())
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_fresh_mac_evidence_frees_hana_after_the_coordinator_exits(self) -> None:
        with PlacementFixture() as fixture:
            older, younger, assignment = self.hana_pair_after_coordinator_exit(fixture)
            key = fixture.server.current_assignments[older.episode]
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older)
            reply, = fixture.server.handle_request(status_wire.PlacementStatusRequest(
                assignment.episode, assignment.attempt))
            assert isinstance(reply, status_wire.PlacementStatusReply)
            assert isinstance(reply.status, status_wire.KnownPlacementStatus)
            self.assertEqual(reply.status.state, placement.ClosedAssignment("provider claim released"))

            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("lost"))
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_kept_claim_with_stale_evidence_blocks_until_the_coordinator_replays(self) -> None:
        with PlacementFixture() as fixture:
            older, younger, assignment, claim = self.consumed_hana_pair(fixture)
            fixture.clock.advance(1)
            evidence = publish_candidate(fixture, older)
            config = fixture.server.last_usable_configuration
            assert isinstance(config, records.MemoryConfig)
            fixture.clock.advance(config.waiting_pass_seconds + conf.read("mac_test").number("probe_timeout_s") + 1)
            self.assertIsInstance(fixture.server.host_evidence(evidence.key), placement.StaleHostEvidence)
            key = self.write_kept_mac_claim(fixture, assignment, claim)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

            _ = fixture.server.handle_request(older)
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("lost"))
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_pending_terminal_cleanup_blocks_the_next_hana_grant(self) -> None:
        with PlacementFixture() as fixture:
            older, younger, assignment, claim = self.consumed_hana_pair(fixture)
            key = self.write_kept_mac_claim(fixture, assignment, claim)
            report = placement.TerminalAttemptReport(placement.AttemptDeclined("lost"),
                placement.DispatchPathPending("adapter cleanup remains unresolved"), fixture.clock.now())
            fixture.server.assignments[key] = replace(fixture.server.assignments[key], terminal_report=report)
            _ = self.write_pending_mac_start(claim)
            fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_settled_mac_report_clears_the_wait_reason_before_the_next_pass(self) -> None:
        with PlacementFixture() as fixture:
            older = placement_request(fixture)
            authorized = authorize_mac(fixture, older)
            assignment = authorized.assignment
            fixture.clock.advance(1)
            waiter = placement_request(fixture, session=OwningSession("waiting-session"))
            _ = publish_candidate(fixture, waiter)
            wait, = fixture.server.handle_request(waiter)
            assert isinstance(wait, wire.PlacementWait), wait
            destination = waiter.constraints.candidates[0].destination
            before, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(before, wire.ViewReply)
            row = next(row for row in before.reading.view.waiting if row.pid == waiter.owner.pid)
            self.assertEqual(row.placement_candidates, (placement.CandidateEligibility(destination,
                placement.TemporaryExclusion("held by submitting-session hana run")),))

            last_pass = fixture.server.last_inputs
            settled, = fixture.server.handle_request(wire.ExecutionReport("settled", assignment, authorized.claim,
                execution_identity.ExecutionNotStarted(), placement.AttemptCompleted(0), placement.DispatchPathSettled()))
            assert isinstance(settled, wire.DispatchStatus), settled
            self.assertEqual(settled.state, placement.ClosedAssignment("completed"))
            after, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(after, wire.ViewReply)
            self.assertIs(fixture.server.last_inputs, last_pass)
            row = next(row for row in after.reading.view.waiting if row.pid == waiter.owner.pid)
            self.assertEqual(row.placement_candidates, (placement.CandidateEligibility(destination, ALLOWED_HOST),))

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_mac_busy_hold_explains_why_the_younger_candidate_waits(self) -> None:
        with PlacementFixture() as fixture:
            older, younger = self.queue_pair(fixture)
            _ = publish_candidate(fixture, younger)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [])
            destination = younger.constraints.candidates[0].destination
            self.assertEqual(fixture.server.placement_eligibility[younger.episode],
                             (placement.CandidateEligibility(destination, ALLOWED_HOST),))
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            row = next(row for row in view.reading.view.waiting if row.pid == younger.owner.pid)
            self.assertEqual(row.placement_candidates, (placement.CandidateEligibility(destination,
                placement.TemporaryExclusion("the target is busy")),))

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_waiter_names_the_lost_run_that_holds_the_mac_and_the_reason(self) -> None:
        with PlacementFixture() as fixture:
            hana = RepositoryScope("hana", HANA_REPOSITORY)
            paths = claim_state.state_paths("mac")
            mirror = claim_state.MacMirrorIdentity(HANA_REPOSITORY, "hana", "hana.json", "hana", fence_generation="a" * 32)
            identity = claim_state.ClaimIdentity("lost-claim", "lost-episode", "lost-attempt")
            fence = claim_state.lost_mac_fence_path(paths, identity, mirror.claim_file)
            fence.parent.mkdir(parents=True)
            record: claim_state.RemoteJobClaim = {
                "claim_id": identity.claim_id, "episode": identity.episode, "attempt": identity.attempt,
                "remote_host": "fixture-mac", "submitting_session": "lost-session", "pid": os.getpid(),
                "proc_start": "ended-start", "what": "clippy hana", "worktree": str(fixture.root),
                "since": "2026-12-22T10:05:00+00:00", "repo_name": "hana", "repo_key": HANA_REPOSITORY,
                "mac_repository": mirror.record(),
                "mac_watch_origin": {"mirror_root": "mirror", "machine_id": "11111111-2222-3333-4444-555555555555"},
            }
            mac_test.write_json(fence, record)
            claims = claim_state.read_lost_mac_fences(paths)

            waiter, other = (placement_request(fixture, session=OwningSession(f"{scope.name}-session"), scope=scope)
                             for scope in (hana, RepositoryScope("other", "https://github.com/fixture/other")))

            def shown() -> dict[str, tuple[str, str]]:
                """Read the wait reason of each request from its own reply and from the queue view."""
                fixture.clock.advance(1)
                reasons: dict[str, tuple[str, str]] = {}
                for request in (waiter, other):
                    _ = publish_candidate(fixture, request, placement.TemporaryExclusion("busy"))
                    reply, = fixture.server.handle_request(request)
                    assert isinstance(reply, wire.PlacementWait), reply
                    view, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(view, wire.ViewReply)
                    row = next(row for row in view.reading.view.waiting if row.pid == request.owner.pid)
                    states = [entry[0].eligibility for entry in (reply.eligibility, row.placement_candidates)]
                    own, listed = (state.reason for state in states if isinstance(state, placement.TemporaryExclusion))
                    reasons[request.episode] = own, listed
                return reasons

            # The watcher gave no reason yet, so the present text stays.
            busy = ("busy", "the target is busy")
            self.assertEqual(shown(), {waiter.episode: busy, other.episode: busy})
            key = claim_state.pending_start_key(identity)
            with (mock.patch.object(gate, "session_units", return_value={"lost-session": UnitLabels("director", unit="organon")}),
                  mock.patch.object(user_zone, "user_zone", return_value=ZoneInfo("Asia/Ho_Chi_Minh"))):
                mac_test.save_lost_claim_reasons(paths, claims, {key: "the Mac does not answer"})
                line = "Mac held by a lost run of organon since 17:05: the Mac does not answer"
                self.assertEqual(shown(), {waiter.episode: (line, line), other.episode: busy})
            self.assertTrue(placement.waits_for_capacity(line))

            mac_test.save_lost_claim_reasons(paths, claims, {})
            self.assertFalse((paths.directory / mac_test.LOST_CLAIM_REASONS).exists())
            self.assertEqual(shown(), {waiter.episode: busy, other.episode: busy})

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_mac_only_waiter_names_the_ended_run_until_cleanup_settles(self) -> None:
        with PlacementFixture() as fixture:
            older = placement_request(fixture, scope=RepositoryScope("hana", HANA_REPOSITORY))
            authorized = authorize_mac(fixture, older)
            key = self.write_kept_mac_claim(fixture, authorized.assignment, authorized.claim)
            report = placement.TerminalAttemptReport(placement.AttemptCompleted(100),
                placement.DispatchPathPending("cleanup not confirmed"), fixture.clock.now())
            fixture.server.assignments[key] = replace(fixture.server.assignments[key], terminal_report=report)
            pending = self.write_pending_mac_start(authorized.claim)
            fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
            fixture.clock.advance(1)

            waiter = placement_request(fixture, session=OwningSession("waiting-session"),
                                       scope=authorized.assignment.destination.scope)
            waiter = replace(waiter, constraints=replace(waiter.constraints, selection=placement.MacOnlyHost()))
            other = placement_request(fixture, session=OwningSession("other-session"), scope=RepositoryScope("other"))
            _ = publish_candidate(fixture, waiter)
            _ = publish_candidate(fixture, other)
            reply, = fixture.connect(waiter).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
            self.assertNotIn(waiter.episode, fixture.server.current_assignments)
            self.assertIsInstance(fixture.connect(other).replies()[0], wire.Assignment)

            expected = placement.CandidateEligibility(waiter.constraints.candidates[0].destination,
                placement.TemporaryExclusion("held by submitting-session hana run (cleanup)"))
            self.assertEqual(reply.eligibility, (expected,))
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            row = next(row for row in view.reading.view.waiting if row.pid == waiter.owner.pid)
            self.assertEqual(row.placement_candidates, (expected,))

            pending.unlink()
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, waiter, placement.TemporaryExclusion("busy"))
            _ = fixture.run_pass()
            self.assertIsInstance(fixture.server.assignments[key].state, placement.ClosedAssignment)
            waiting, = fixture.connect(waiter).replies()
            assert isinstance(waiting, wire.PlacementWait), waiting
            self.assertEqual(waiting.eligibility, (replace(expected, eligibility=placement.TemporaryExclusion("busy")),))
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            row = next(row for row in view.reading.view.waiting if row.pid == waiter.owner.pid)
            self.assertEqual(row.placement_candidates,
                             (replace(expected, eligibility=placement.TemporaryExclusion("the target is busy")),))

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_settled_decline_blocks_the_next_hana_grant_until_release_evidence(self) -> None:
        with PlacementFixture() as fixture:
            older, younger, assignment, claim = self.consumed_hana_pair(fixture)
            key = self.write_kept_mac_claim(fixture, assignment, claim)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older)
            fixture.clock.advance(1)
            report = placement.TerminalAttemptReport(placement.AttemptDeclined("lost"),
                placement.DispatchPathSettled(), fixture.clock.now())
            fixture.server.assignments[key] = replace(fixture.server.assignments[key], terminal_report=report)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

            _ = publish_candidate(fixture, older)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("lost"))
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_open_whole_mac_and_repository_assignments_block_each_other(self) -> None:
        whole_mac = WholeMacScope()
        for scopes in ((whole_mac, FIXTURE_MAC_SCOPE), (FIXTURE_MAC_SCOPE, whole_mac)):
            with self.subTest(scopes=scopes), PlacementFixture() as fixture:
                older, younger = self.queue_pair(fixture, older_scope=scopes[0], younger_scope=scopes[1])
                _ = publish_candidate(fixture, older)
                _ = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

                fixture.clock.advance(1)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode])

                fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_an_abandoned_mac_start_allows_the_next_hana_grant(self) -> None:
        for case in ("claim absent", "kept claim", "live unconfirmed holder"):
            with self.subTest(case=case), PlacementFixture() as fixture:
                scope = RepositoryScope("hana", HANA_REPOSITORY)
                older = placement_request(fixture, scope=scope)
                younger = placement_request(fixture, session=OwningSession("younger-session"), scope=scope)
                _ = publish_candidate(fixture, older)
                assignment = assignment_for(fixture, older)
                self.assertIsInstance(fixture.connect(younger).replies()[-1], wire.PlacementWait)
                claim = adopt_assignment(fixture, older, assignment)
                self.assertEqual(fixture.server.handle_request(consume_permission("consume-mac", assignment, claim)),
                                 [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])
                key = fixture.server.current_assignments[older.episode]
                if case != "kept claim":
                    fixture.server.assignments[key] = replace(fixture.server.assignments[key],
                        holder=placement.ClaimHolderUnconfirmed("not recorded"))
                if case == "kept claim":
                    self.write_mac_claim(fixture, assignment, claim, coordinator_holder(assignment))
                elif case == "live unconfirmed holder":
                    runner = fixture.proc.spawn()
                    holder = placement.ClaimHolderIdentity(older.owner.host, runner.pid, runner.start_time)
                    self.write_mac_claim(fixture, assignment, claim, holder)
                pending = self.write_pending_mac_start(claim)
                fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, older)
                _ = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
                self.assertTrue(pending.exists())
                expected = [older.episode] if case == "live unconfirmed holder" else [older.episode, younger.episode]
                self.assertEqual(self.assigned(fixture, older, younger), expected)

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_kept_mac_start_closes_and_hands_cleanup_to_the_next_hana_step(self) -> None:
        for blocker in ("none", "holder", "owner", "Mac process", "scan unavailable", "scan missing"):
            with self.subTest(blocker=blocker), PlacementFixture() as fixture:
                older, younger, assignment, claim = self.consumed_hana_pair(fixture)
                server = fixture.server
                holder = fixture.proc.spawn()
                identity = placement.ClaimHolderIdentity(server.host, holder.pid, holder.start_time)
                key = server.current_assignments[older.episode]
                server.assignments[key] = replace(server.assignments[key], holder=identity)
                self.write_mac_claim(fixture, assignment, claim, identity)
                paths = claim_state.state_paths(claim.target)
                path = mac_test.claim_path(paths, claim.scope)
                record = claim_state.read_run(path)
                assert isinstance(record, dict) and "remote_host" in record
                record["cleanup_pending"] = True
                mac_test.write_json(path, record)
                pending = claim_state.claim_pending_start(paths, path, record)
                pending.parent.mkdir(parents=True, exist_ok=True)
                _ = pending.write_text(offload.MIRROR_OBSERVATION_ONLY)
                if blocker != "holder":
                    fixture.proc.kill(holder)
                waiters = [younger.episode]
                if blocker != "owner":
                    fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
                else:
                    own_waiter = replace(placement_request(fixture, scope=claim.scope), owner=older.owner,
                                         run=older.run)
                    self.assertIsInstance(fixture.connect(own_waiter).replies()[-1], wire.PlacementWait)
                    waiters.append(own_waiter.episode)
                fixture.clock.advance(1)
                owner = placement.CleanupOwner.LIVE if blocker == "holder" else placement.CleanupOwner.ENDED
                execution: execution_identity.ExecutionEvidence = execution_identity.ExecutionNotStarted()
                if blocker == "Mac process":
                    execution = execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                        claim.target, "", 123, "start"))
                elif blocker == "scan unavailable":
                    execution = execution_identity.ExecutionEvidenceUnavailable("the process scan failed", fixture.clock.now())
                for request in (older, younger):
                    evidence = replace(publish_candidate(fixture, request),
                        cleanup_claims=(placement.RetainedCleanupClaim(claim, "cleanup pending", owner),),
                        executions=() if blocker == "scan missing" else ((claim, execution),))
                    fixture.provider_evidence[evidence.key] = evidence
                    server.publish_host_evidence(evidence)
                _ = fixture.run_pass()
                self.assertTrue(pending.exists())
                if blocker != "none":
                    self.assertIn(older.episode, server.current_assignments)
                    self.assertTrue(server.current_assignments.keys().isdisjoint(waiters))
                    self.assertEqual(claim_state.read_run(path), record)
                    continue
                self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])
                self.assertEqual(server.assignments[key].state, placement.ClosedAssignment("lost"))
                granted = server.assignments[server.current_assignments[younger.episode]].assignment
                take = mac_test.CliArguments()
                take.pid = younger.owner.pid
                take.remote = granted.destination.host
                take.claim_id = execution_identity.assigned_claim_id(granted.episode, granted.attempt)
                take.episode, take.attempt = granted.episode, granted.attempt
                with claim_state.locked(paths.lock):
                    reply = mac_test.claim_once(take, paths, claim.scope,
                        session=granted.session, assignment=granted)
                assert isinstance(reply, mac_test.ClaimFinished), reply
                self.assertEqual(reply.status, 13)
                saved = claim_state.read_run(path)
                assert isinstance(saved, dict)
                self.assertEqual(saved["pid"], take.pid)
                self.assertEqual(claim_state.claim_identity(saved), claim_state.claim_identity(record))
                self.assertEqual(saved.get("cleanup_request_id"), take.claim_id)
                self.assertTrue(pending.exists())

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_normal_hana_grant_waits_for_the_copy_claim_to_end(self) -> None:
        for gives_way in (False, True):
            with self.subTest(gives_way=gives_way), PlacementFixture() as fixture:
                parent = fixture.request(run=fixture.run_owner())
                _ = only_admitted(fixture.connect(parent).replies())
                scope = RepositoryScope("hana", HANA_REPOSITORY)
                now = fixture.clock.now()
                copy = replace(placement_request(fixture, since=now - 60, scope=scope),
                               purpose=placement.SpeculativeCopy(parent.episode, now - 60))
                _ = publish_candidate(fixture, copy)
                assignment = assignment_for(fixture, copy)
                claim = adopt_assignment(fixture, copy, assignment)
                self.assertEqual(fixture.server.handle_request(consume_permission("consume-copy", assignment, claim)),
                                 [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])
                self.write_mac_claim(fixture, assignment, claim, coordinator_holder(assignment), copy=gives_way)
                younger = placement_request(fixture, session=OwningSession("younger-session"),
                                            since=now - 10, scope=scope)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, younger)
                self.assertEqual(fixture.server.current_assignments[copy.episode],
                                 execution_identity.attempt_key(assignment.episode, assignment.attempt))
                with mock.patch.object(mac_test, "stop_copy") as stop:
                    reply, = fixture.server.handle_request(younger)
                self.assertIsInstance(reply, wire.PlacementWait)
                if gives_way:
                    paths = claim_state.state_paths(assignment.destination.target)
                    path = mac_test.claim_path(paths, scope)
                    stop.assert_called_once_with(claim_state.read_run(path))
                    path.unlink()
                    fixture.clock.advance(1)
                    _ = publish_candidate(fixture, younger)
                    _ = fixture.run_pass()
                    reply, = fixture.server.handle_request(younger)
                    assert isinstance(reply, wire.Assignment), reply
                    self.assertEqual(reply.assignment.destination, assignment.destination)
                else:
                    stop.assert_not_called()

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_mac_holder_exit_allows_the_next_hana_grant(self) -> None:
        with PlacementFixture() as fixture:
            older, younger = self.queue_pair(fixture)
            _ = publish_candidate(fixture, older)
            assignment = assignment_for(fixture, older)
            claim = adopt_assignment(fixture, older, assignment)
            self.assertEqual(fixture.server.handle_request(consume_permission("consume-mac", assignment, claim)),
                             [wire.FirstAuthorization(assignment, claim, item=records.MISSING_ITEM)])
            key = fixture.server.current_assignments[older.episode]
            fixture.proc.kill(wire.Owner(older.owner.pid, older.owner.start_time))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertEqual(fixture.server.assignments[key].state, placement.ClosedAssignment("lost"))
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_restart_keeps_two_open_hana_assignments_and_refuses_a_third(self) -> None:
        with PlacementFixture() as fixture:
            older, younger = self.queue_pair(fixture)
            _ = publish_candidate(fixture, older)
            first = assignment_for(fixture, older)
            second = replace(first, episode=younger.episode, attempt="second-attempt",
                             owner=younger.owner, session=younger.constraints.session, since=younger.since)
            key = execution_identity.attempt_key(second.episode, second.attempt)
            fixture.server.assignments[key] = records.SavedPlacementAssignment(second)
            fixture.server.current_assignments[younger.episode] = key
            fixture.server.persist()
            expected = fixture.server.assignments.copy()
            fixture.restart()

            third = placement_request(fixture, session=OwningSession("third-session"))
            _ = publish_candidate(fixture, third)
            reply, = fixture.server.handle_request(third)
            self.assertIsInstance(reply, wire.PlacementWait)
            self.assertEqual(self.assigned(fixture, older, younger, third), [older.episode, younger.episode])
            self.assertEqual(fixture.server.assignments, expected)

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_the_mac_free_reading_must_be_newer_than_the_busy_reading(self) -> None:
        for free_delay in (-1, 0, 1):
            with self.subTest(free_delay=free_delay), PlacementFixture() as fixture:
                older, younger = self.queue_pair(fixture)
                if free_delay < 0:
                    _ = publish_candidate(fixture, younger)
                    fixture.clock.advance(1)
                _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
                if free_delay >= 0:
                    fixture.clock.advance(free_delay)
                    _ = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [older.episode] if free_delay > 0 else [])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_skipped_overlapping_waiter_does_not_disable_the_mac_busy_hold(self) -> None:
        with PlacementFixture() as fixture:
            older, younger = self.queue_pair(fixture)
            overlapping = placement_request(fixture, session=OwningSession("overlapping-session"),
                                            since=fixture.clock.now() - 20, scope=WholeMacScope())
            self.assertIsInstance(fixture.connect(overlapping).replies()[-1], wire.PlacementWait)

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, younger)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            fixture.clock.advance(1)
            key = fixture.server.host_evidence_key(overlapping, overlapping.constraints.candidates[0].destination)
            fixture.server.publish_host_evidence(placement.HostEvidenceUnavailable(
                key, fixture.clock.now(), "not read"))

            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, overlapping, younger), [])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_whole_mac_free_reading_cannot_clear_a_repository_busy_reading(self) -> None:
        with PlacementFixture() as fixture:
            older, younger = self.queue_pair(fixture, younger_scope=WholeMacScope())
            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertNotIn(older.episode, self.assigned(fixture, older, younger),
                             "The whole-Mac reading gave the busy repository step a slot.")

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_busy_whole_mac_does_not_hold_a_free_repository(self) -> None:
        for source in ("reading", "earlier reading", "refusal"):
            with self.subTest(source=source), PlacementFixture() as fixture:
                older = placement_request(fixture, since=fixture.clock.now() - 60, scope=WholeMacScope())
                if source == "refusal":
                    _ = publish_candidate(fixture, older)
                    assignment = assignment_for(fixture, older)
                    refused, = fixture.server.handle_request(wire.ClaimFailure("whole-mac-busy", assignment, "busy"))
                    assert isinstance(refused, wire.DispatchStatus)
                    self.assertEqual(refused.state, placement.ClosedAssignment("busy"))
                    fixture.clock.advance(1)
                    _ = publish_candidate(fixture, older, placement.TemporaryExclusion("disk"))
                else:
                    self.assertIsInstance(fixture.connect(older).replies()[-1], wire.PlacementWait)
                    _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
                if source == "earlier reading":
                    fixture.clock.advance(1)
                younger = placement_request(fixture, session=OwningSession("younger-session"),
                                            since=fixture.clock.now() - 10, scope=RepositoryScope("other"))
                _ = publish_candidate(fixture, younger)
                _ = fixture.connect(younger).replies()
                _ = fixture.run_pass()
                if source == "earlier reading":
                    self.assertEqual(self.assigned(fixture, older, younger), [])
                    fixture.clock.advance(1)
                    worker = fixture.server.host_targets[("mac", "mac")]
                    assert isinstance(worker, ManualEvidenceWorker)
                    older_key = self.provide(fixture, older, placement.TemporaryExclusion("busy"))
                    self.assertEqual(worker.probe_next(), older_key)
                    _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @staticmethod
    def run_pass_with_late_reading(fixture: PlacementFixture, worker: service.HostEvidenceWorker,
                                   reading: placement.FreshHostEvidence) -> None:
        share_readings = cast(Callable[[list[wire.PlacementRequest]],
            dict[tuple[str, placement.PlacementDestination], float]],
            getattr(fixture.server, "_newer_remote_free_readings"))

        def publish_after_selection(queued: list[wire.PlacementRequest]
                                    ) -> dict[tuple[str, placement.PlacementDestination], float]:
            shared = share_readings(queued)
            worker.publish(reading, worker.clock.monotonic())
            return shared

        with mock.patch.object(fixture.server, "_newer_remote_free_readings", side_effect=publish_after_selection):
            _ = fixture.run_pass()

    def repository_grant_after_a_late_busy_reading(self, *, first_hold: bool) -> tuple[list[str], str]:
        with PlacementFixture() as fixture:
            fixture.configure(waiting_pass_seconds=1)
            _ = write_config_fixture(fixture.root / "mac_test.conf", "probe_timeout_s=5\n", template="mac_test")
            _ = fixture.run_pass()
            at_100 = fixture.clock.now()
            older = placement_request(fixture, since=at_100 - 60, scope=WholeMacScope())
            same = placement_request(fixture, session=OwningSession("same-destination"),
                                     since=at_100 - 20, scope=WholeMacScope())
            self.assertIsInstance(fixture.connect(older).replies()[-1], wire.PlacementWait)
            self.assertIsInstance(fixture.connect(same).replies()[-1], wire.PlacementWait)
            older_key = fixture.server.host_evidence_key(older, older.constraints.candidates[0].destination)
            fixture.server.publish_host_evidence(placement.HostEvidenceUnavailable(older_key, at_100, "not read"))
            worker = fixture.server.host_targets[("mac", "mac")]
            busy = placement.TemporaryExclusion("busy")

            fixture.clock.advance(1)
            if first_hold:
                _ = publish_candidate(fixture, same)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, older, same), [])

            fixture.clock.advance(2)
            _ = publish_candidate(fixture, same)
            # The older probe publishes after candidate selection at 103.
            self.run_pass_with_late_reading(fixture, worker, placement.FreshHostEvidence(
                older_key, at_100 + 2, "host-generation-a", busy))
            cancelled, = fixture.server.handle_request(wire.CancelPlacement(
                "leave", same.episode, same.owner, "the step ended"))
            self.assertIsInstance(cancelled, wire.Ok)

            fixture.clock.advance(1)
            # The next probe started before 103 and publishes at 104.
            fixture.server.publish_host_evidence(placement.FreshHostEvidence(
                older_key, at_100 + 2.5, "host-generation-a", busy))
            repository = placement_request(fixture, session=OwningSession("repository"),
                                           since=at_100 - 10, scope=RepositoryScope("other"))
            _ = publish_candidate(fixture, repository)
            self.assertIsInstance(fixture.connect(repository).replies()[-1], wire.PlacementWait)

            fixture.clock.advance(5.5)
            _ = fixture.run_pass()
            return self.assigned(fixture, older, repository), repository.episode

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_same_destination_busy_reading_does_not_start_the_repository_hold(self) -> None:
        assigned, _ = self.repository_grant_after_a_late_busy_reading(first_hold=True)
        self.assertEqual(assigned, [])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_late_first_busy_reading_keeps_the_repository_hold_start(self) -> None:
        assigned, repository = self.repository_grant_after_a_late_busy_reading(first_hold=False)
        self.assertEqual(assigned, [repository])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_late_busy_reading_expires_before_the_shared_hold(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure(waiting_pass_seconds=1)
            _ = write_config_fixture(fixture.root / "mac_test.conf", "probe_timeout_s=5\n", template="mac_test")
            _ = fixture.run_pass()
            older, younger = self.queue_pair(fixture)
            older_key = fixture.server.host_evidence_key(older, older.constraints.candidates[0].destination)
            worker = fixture.server.host_targets[("mac", "mac")]

            fixture.clock.advance(2)
            busy = placement.FreshHostEvidence(
                older_key, fixture.clock.now(), "host-generation-a", placement.TemporaryExclusion("busy"))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, younger)
            with mock.patch.object(worker, "expedite", wraps=worker.expedite) as expedited:
                self.run_pass_with_late_reading(fixture, worker, busy)
            expedited.assert_called_once_with(older_key)
            self.assertEqual(self.assigned(fixture, older, younger), [])

            fixture.clock.advance(5.5)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_busy_waiter_does_not_hold_the_newest_speculative_copy(self) -> None:
        with PlacementFixture() as fixture:
            parent = fixture.request(run=fixture.run_owner())
            _ = only_admitted(fixture.connect(parent).replies())
            now = fixture.clock.now()
            older = placement_request(fixture, since=now - 60)
            self.assertIsInstance(fixture.connect(older).replies()[-1], wire.PlacementWait)
            first = replace(placement_request(fixture, since=now - 20, session=OwningSession("first-copy")),
                            purpose=placement.SpeculativeCopy(parent.episode, now - 20))
            newest = replace(placement_request(fixture, since=now - 10, session=OwningSession("newest-copy")),
                             purpose=placement.SpeculativeCopy(parent.episode, now - 10))
            self.assertIsInstance(fixture.connect(first).replies()[-1], wire.PlacementWait)
            self.assertIsInstance(fixture.connect(newest).replies()[-1], wire.PlacementWait)

            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            _ = publish_candidate(fixture, first)
            _ = publish_candidate(fixture, newest)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, first, newest), [newest.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_two_contenders_expedite_the_same_busy_reading_once(self) -> None:
        with PlacementFixture() as fixture:
            older, first = self.queue_pair(fixture)
            second = placement_request(fixture, session=OwningSession("second-contender"),
                                       since=fixture.clock.now() - 5)
            self.assertIsInstance(fixture.connect(second).replies()[-1], wire.PlacementWait)
            older_key = fixture.server.host_evidence_key(older, older.constraints.candidates[0].destination)
            fixture.server.publish_host_evidence(placement.HostEvidenceUnavailable(
                older_key, fixture.clock.now(), "not read"))
            worker = fixture.server.host_targets[("mac", "mac")]
            assert isinstance(worker, ManualEvidenceWorker)

            fixture.clock.advance(1)
            _ = publish_candidate(fixture, first)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, first, second), [])

            fixture.clock.advance(1)
            busy = placement.TemporaryExclusion("busy")
            late = placement.FreshHostEvidence(older_key, fixture.clock.now(), "host-generation-a", busy)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, first)
            _ = publish_candidate(fixture, second)
            _ = self.provide(fixture, older, busy)
            expedite = worker.expedite

            def expedite_and_publish(key: placement.HostEvidenceKey) -> None:
                expedite(key)
                self.assertEqual(worker.probe_next(), key)

            with mock.patch.object(worker, "expedite", side_effect=expedite_and_publish) as expedited:
                self.run_pass_with_late_reading(fixture, worker, late)
            expedited.assert_called_once_with(older_key)
            self.assertEqual(self.assigned(fixture, older, first, second), [])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_newer_free_reading_replaces_only_busy_eligibility(self) -> None:
        for reason in ("blocked", "disk", "busy"):
            with self.subTest(reason=reason), PlacementFixture() as fixture:
                older, younger = self.queue_pair(fixture)
                _ = publish_candidate(fixture, older, placement.TemporaryExclusion(reason))
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, younger)
                _ = fixture.run_pass()
                winner = older if reason == "busy" else younger
                self.assertEqual(self.assigned(fixture, older, younger), [winner.episode])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_a_step_that_also_allows_local_execution_keeps_its_mac_order(self) -> None:
        with PlacementFixture() as fixture:
            fixture.hold_starts()
            older, younger = self.queue_pair(fixture, mac_only=False)
            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, younger)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [older.episode])
            self.assertEqual(assignment_for(fixture, older).destination, older.constraints.candidates[0].destination)

    def test_the_older_request_is_probed_next_and_takes_the_mac(self) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            order = self.mac_order(fixture)
            fixture.clock.advance(1)
            _ = self.provide(fixture, order.older, ALLOWED_HOST)
            self.assertEqual(order.worker.probe_next(), order.older_key)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.older.episode])

    def test_each_mac_grant_saves_asked_at_given_at_destination_and_run(self) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            order = self.mac_order(fixture)
            fixture.clock.advance(1)
            _ = self.provide(fixture, order.older, ALLOWED_HOST)
            _ = order.worker.probe_next()
            _ = fixture.run_pass()
            destination = order.older.constraints.candidates[0].destination
            grants = (fixture.server.state_dir / service.MAC_GRANTS_FILE).read_text().splitlines()
            self.assertEqual([json.loads(line) for line in grants], [{
                "asked_at": store.utc_iso(order.older.since), "given_at": store.utc_iso(fixture.clock.now()),
                "destination": {"target": destination.target, "host": destination.host,
                                "scope": cast(claim_state.RepositoryScope, destination.scope).name},
                "run": {"episode": order.older.episode, "attempt": assignment_for(fixture, order.older).attempt,
                        "host": order.older.owner.host, "pid": order.older.owner.pid,
                        "start_time": order.older.owner.start_time}}])

    @mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)
    def test_the_older_busy_reading_expires_with_its_own_probe_timeout(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure(waiting_pass_seconds=1)
            settings = fixture.root / "older-mac.conf"
            _ = write_config_fixture(settings, "probe_timeout_s=5\n", template="mac_test")
            older = placement_request(fixture, since=fixture.clock.now() - 60)
            candidate = replace(older.constraints.candidates[0], settings=placement.ExplicitProviderSettings(settings))
            older = replace(older, constraints=replace(older.constraints, candidates=(candidate,)))
            self.assertIsInstance(fixture.connect(older).replies()[-1], wire.PlacementWait)
            younger = placement_request(fixture, session=OwningSession("younger-session"),
                                        since=fixture.clock.now() - 10)
            self.assertIsInstance(fixture.connect(younger).replies()[-1], wire.PlacementWait)

            _ = publish_candidate(fixture, younger)
            fixture.clock.advance(1)
            _ = publish_candidate(fixture, older, placement.TemporaryExclusion("busy"))
            fixture.clock.advance(HOLD_SECONDS)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [])

            fixture.clock.advance(0.01)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, older, younger), [younger.episode])

    def test_the_hold_never_lasts_past_one_probe_when_the_probe_fails_or_never_answers(self) -> None:
        for probe in ("fails", "never answers"):
            with (self.subTest(probe=probe), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                order = self.mac_order(fixture)
                if probe == "fails":
                    fixture.clock.advance(1)
                    fixture.provider_evidence[order.older_key] = placement.HostEvidenceUnavailable(
                        order.older_key, fixture.clock.now(), "SSH probe could not start")
                    self.assertEqual(order.worker.probe_next(), order.older_key)
                else:
                    fixture.clock.advance(HOLD_SECONDS)
                    _ = publish_candidate(fixture, order.younger)
                    _ = fixture.run_pass()
                    self.assertEqual(self.assigned(fixture, order.older, order.younger), [])
                    fixture.clock.advance(0.01)
                    _ = publish_candidate(fixture, order.younger)
                _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.younger.episode])

    def test_the_hold_ends_when_the_older_request_leaves_the_queue(self) -> None:
        with PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker):
            order = self.mac_order(fixture)
            reply, = fixture.server.handle_request(wire.CancelPlacement(
                "leave", order.older.episode, order.older.owner, "the step ended"))
            self.assertIsInstance(reply, wire.Ok)
            _ = fixture.run_pass()
            self.assertEqual(self.assigned(fixture, order.older, order.younger), [order.younger.episode])
            self.assertEqual(fixture.server.placement_holds, {})

    def test_older_requests_that_cannot_use_the_mac_never_keep_it_from_a_younger_one(self) -> None:
        """11-15 10:44-11:04: two older cargo-liner steps waited on natedev memory and could not use the Mac.

        The tile nextest read the cargo-liner scope free. Each new tile reading started new holds for the older
        steps, and the tile reading expired before both older probes answered. The tile nextest never got the Mac.
        """
        for refusal in ("blocked", "disk"):
            with (self.subTest(refusal=refusal), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                fixture.configure(waiting_pass_seconds=1)
                _ = write_config_fixture(fixture.root / "mac_test.conf", "probe_timeout_s=5\n", template="mac_test")
                fixture.free(0)
                fixture.hold_starts()
                _ = fixture.run_pass()
                readings: dict[placement.HostEvidenceKey, placement.HostEligibility] = {}
                older: list[wire.PlacementRequest] = []
                for name, age in (("handler-mend", 1500), ("handler-clippy", 1400)):
                    request = placement_request(fixture, session=OwningSession(name), since=fixture.clock.now() - age)
                    request = replace(request, constraints=replace(request.constraints,
                        candidates=(*request.constraints.candidates, local_candidate(fixture))))
                    readings[self.provide(fixture, request, placement.TemporaryExclusion(refusal))] = (
                        placement.TemporaryExclusion(refusal))
                    self.assertIsInstance(fixture.connect(request).replies()[-1], wire.PlacementWait)
                    older.append(request)
                tile = placement_request(fixture, session=OwningSession("tile-nextest"),
                                         since=fixture.clock.now() - 1300)
                readings[self.provide(fixture, tile, ALLOWED_HOST)] = ALLOWED_HOST
                self.assertIsInstance(fixture.connect(tile).replies()[-1], wire.PlacementWait)
                worker = fixture.server.host_targets[("mac", "mac")]
                assert isinstance(worker, ManualEvidenceWorker)
                for _probe in range(15):
                    # Each Mac probe takes four seconds, so three probes outlast one reading.
                    fixture.clock.advance(4)
                    for key, eligibility in readings.items():
                        fixture.provider_evidence[key] = placement.FreshHostEvidence(
                            key, fixture.clock.now(), "host-generation-a", eligibility)
                    _ = worker.probe_next()
                    _ = fixture.run_pass()
                self.assertEqual(self.assigned(fixture, *older, tile), [tile.episode])


NatedevCause = records.HeadCause | records.WaitReason | wire.CloudSlotWait | wire.PlacementEvidenceWait | wire.PlacementResourceWait


class NamedTargetHoldTests(unittest.TestCase):
    def hold(self, target: str, *, keep: tuple[build_hold.ProcessIdentity, ...] = ()) -> Path:
        with ssh_hold_target(target):
            directory = build_hold.holder_directory()
            identity = build_hold.HolderIdentity("hold-fixture", "hold fixture")
            _ = build_hold.write_hold(directory, identity, "inspect target", build_hold.NoReleaseEta(),
                                      datetime.now(UTC), keep)
            return build_hold.holder_path(directory, identity.key)

    def test_a_named_hold_keeps_a_waiter_in_place_until_release(self) -> None:
        for target in ("mac", "mac-linux"):
            with self.subTest(target=target), PlacementFixture() as fixture:
                request = (placement_request(fixture) if target == "mac"
                           else mac_linux_and_natedev_request(fixture, natedev=False))
                request = replace(request, constraints=replace(request.constraints, selection=placement.PinnedHost(target)))
                path = self.hold(target)
                _ = publish_candidate(fixture, request)
                wait, = fixture.connect(request).replies()
                assert isinstance(wait, wire.PlacementWait), wait
                self.assertEqual(wait.position, 1)
                self.assertEqual(wait.wait, wire.PlacementResourceWait(
                    target, placement.TARGET_HELD, placement.ResourceHolderUnit("hold fixture")))
                self.assertNotIn(request.episode, fixture.server.current_assignments)
                path.unlink()
                _ = fixture.run_pass()
                granted = assignment_for(fixture, request)
                self.assertEqual(granted.since, request.since)
                self.assertEqual(granted.destination.target, target)

    def test_mac_block_allows_only_the_kept_guest_owner_in_one_pass(self) -> None:
        with PlacementFixture() as fixture:
            other = mac_linux_and_natedev_request(fixture, natedev=False)
            kept = mac_linux_and_natedev_request(fixture, natedev=False)
            directory = fixture.root / "mac-block"
            directory.mkdir()
            with mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(directory)}):
                now = datetime.now(UTC)
                block = mac_test.PendingMacBlock("holder", "maintenance", now, now + timedelta(hours=1),
                    mac_test.HolderQueue("holder"), mac_test.NO_SHOWRUNNER, "not_configured",
                    mac_test.WaitingOnLocalRun("a build"),
                    keep=(build_hold.ProcessIdentity(kept.owner.pid, kept.owner.start_time),))
                mac_test.write_block(directory / "block.json", block)
                for request in (other, kept):
                    _ = publish_candidate(fixture, request, placement.TemporaryExclusion("busy"))
                    wait, = fixture.connect(request).replies()
                    self.assertIsInstance(wait, wire.PlacementWait)
                _ = publish_candidate(fixture, kept)
                _ = publish_candidate(fixture, other)
                _ = fixture.run_pass()
                self.assertNotIn(other.episode, fixture.server.current_assignments)
                self.assertIn(kept.episode, fixture.server.current_assignments)
                self.assertEqual(assignment_for(fixture, kept).destination.target, "mac-linux")

    def test_a_named_hold_releases_an_unstarted_offer_for_a_kept_run(self) -> None:
        for target in ("mac", "mac-linux"):
            with self.subTest(target=target), PlacementFixture() as fixture:
                other, kept = [placement_request(fixture) if target == "mac"
                               else mac_linux_and_natedev_request(fixture, natedev=False) for _ in range(2)]
                _ = publish_candidate(fixture, other)
                offer = assignment_for(fixture, other)
                _ = self.hold(target, keep=(build_hold.ProcessIdentity(kept.owner.pid, kept.owner.start_time),))
                wait, = fixture.server.handle_request(other)
                self.assertIsInstance(wait, wire.PlacementWait)
                _ = publish_candidate(fixture, kept)
                _ = fixture.run_pass()
                self.assertEqual(assignment_for(fixture, kept).destination.target, target)
                saved = fixture.server.assignments[execution_identity.attempt_key(offer.episode, offer.attempt)]
                self.assertIsInstance(saved.state, placement.ClosedAssignment)

    def test_a_named_hold_checks_an_offer_again_before_launch(self) -> None:
        for target in ("mac", "mac-linux"):
            with self.subTest(target=target), PlacementFixture() as fixture:
                request = (placement_request(fixture) if target == "mac"
                           else mac_linux_and_natedev_request(fixture, natedev=False))
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                if target == "mac":
                    claim = adopt_assignment(fixture, request, assignment)
                    consume = consume_permission("named-hold", assignment, claim)
                else:
                    gate_process = guest_gate(fixture, assignment)
                    destination = assignment.destination
                    claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                        mac_test.MAC_LINUX_CLAIM_ID_PREFIX + "fixture", assignment.episode, assignment.attempt)
                    holder = placement.ClaimHolderIdentity(assignment.owner.host, gate_process.pid, gate_process.start_time)
                    consume = wire.ConsumePermission("named-hold", assignment, claim, holder, guest_proof_required=True)
                with mock.patch.object(mac_run, "claim_held", return_value=True):
                    # A block takes the claim lock. No permission can pass while the block is written.
                    with claim_state.locked(mac_test.state_paths().lock):
                        changing, = fixture.server.handle_request(replace(consume, request_id="claim-lock"))
                    assert isinstance(changing, wire.DispatchStatus), changing
                    self.assertEqual(changing.permission, placement.NoLaunchPermission(placement.TARGET_HOLD_CHANGING))
                    path = self.hold(target)
                    refused, = fixture.server.handle_request(consume)
                    assert isinstance(refused, wire.DispatchStatus), refused
                    self.assertEqual(refused.permission, placement.NoLaunchPermission(placement.TARGET_HELD))
                    path.unlink()
                    kept = build_hold.ProcessIdentity(request.owner.pid, request.owner.start_time)
                    _ = self.hold(target, keep=(kept,))
                    started, = fixture.server.handle_request(replace(consume, request_id="named-hold-keep"))
                    self.assertIsInstance(started, wire.FirstAuthorization)


class NatedevOnlyHoldTests(unittest.TestCase):
    """Rule 9: a natedev guard holds natedev only. A free Mac takes a waiting run that allows the Mac."""

    def mac_takes_the_follower(self, fixture: PlacementFixture) -> records.HeadCause:
        head = local_cargo_request(fixture)
        waiting, = fixture.connect(head).replies()
        assert isinstance(waiting, wire.PlacementWait) and isinstance(waiting.wait, wire.Wait), waiting
        assert isinstance(waiting.wait.reason, records.HeadAdmissionStatus), waiting.wait
        self.assertEqual(waiting.position, 1)

        fixture.clock.advance(1)
        mac_only = placement_request(fixture)
        _ = publish_candidate(fixture, mac_only)
        follower = replace(mac_only, constraints=replace(mac_only.constraints,
            candidates=(local_candidate(fixture), *mac_only.constraints.candidates)))
        reply, = fixture.connect(follower).replies()
        assert isinstance(reply, wire.Assignment), reply
        self.assertEqual(reply.assignment.destination, mac_only.constraints.candidates[0].destination)
        self.assertEqual(fixture.queue_pids()[0], head.owner.pid)
        self.assertNotIn(follower.episode, fixture.server.reservations)
        return waiting.wait.reason.cause

    def test_a_run_behind_a_natedev_build_space_wait_can_take_the_mac(self) -> None:
        with mock.patch.object(store, "host_name", return_value="natedev"), PlacementFixture() as fixture:
            write_memory_config(fixture.root / "build_admission.conf", free_floor_gib="150")
            hold = records.BuildSpaceLow(125, 150)
            _ = fixture.enter_context(mock.patch.object(fixture.readings, "build_space", return_value=hold))
            self.assertEqual(self.mac_takes_the_follower(fixture), hold)

    def test_a_run_behind_a_natedev_memory_wait_can_take_the_mac(self) -> None:
        with PlacementFixture() as fixture:
            _ = only_admitted(fixture.server.handle_request(fixture.request(need=GIB)))
            fixture.allow_next_start()
            fixture.free(2 * GIB)
            self.assertIsInstance(self.mac_takes_the_follower(fixture), records.NeedsMemory)

    def mac_takes_the_run_after_a_natedev_wait(
            self, fixture: PlacementFixture,
            hold_natedev: Callable[[wire.PlacementRequest], wire.PlacementRequest] = lambda request: request,
    ) -> NatedevCause:
        """Make the run wait on natedev while the Mac is busy, then free the Mac. Return the natedev cause."""
        mac_only = placement_request(fixture)
        request = hold_natedev(replace(mac_only, constraints=replace(mac_only.constraints,
            candidates=(local_candidate(fixture), *mac_only.constraints.candidates))))
        _ = publish_candidate(fixture, mac_only, placement.TemporaryExclusion("busy"))
        waiting = fixture.connect(request).replies()[-1]
        assert isinstance(waiting, wire.PlacementWait), waiting
        _ = publish_candidate(fixture, mac_only)
        _ = fixture.run_pass()
        mac = mac_only.constraints.candidates[0].destination
        self.assertIn(request.episode, fixture.server.current_assignments, "the free Mac did not take the run")
        self.assertEqual(fixture.server.assignments[fixture.server.current_assignments[request.episode]]
                         .assignment.destination, mac)
        # The next request of the run gets the Mac assignment, not the natedev wait.
        reply, = fixture.server.handle_request(request)
        assert isinstance(reply, wire.Assignment), reply
        self.assertEqual(reply.assignment.destination, mac)
        self.assertNotIn(request.episode, fixture.server.reservations)
        wait = waiting.wait
        if isinstance(wait, wire.Wait):
            return wait.reason.cause if isinstance(wait.reason, records.HeadAdmissionStatus) else wait.reason
        return wait

    def test_a_natedev_build_space_hold_never_keeps_a_free_mac_from_a_run_that_allows_it(self) -> None:
        with mock.patch.object(store, "host_name", return_value="natedev"), PlacementFixture() as fixture:
            write_memory_config(fixture.root / "build_admission.conf", free_floor_gib="150")
            _ = fixture.enter_context(mock.patch.object(fixture.readings, "build_space",
                                                        return_value=records.BuildSpaceLow(125, 150)))
            self.assertEqual(self.mac_takes_the_run_after_a_natedev_wait(fixture), records.BuildSpaceLow(125, 150))

    def test_full_or_pressured_natedev_memory_never_keeps_a_free_mac_from_a_run_that_allows_it(self) -> None:
        for pressure in (False, True):
            with self.subTest(pressure=pressure), PlacementFixture() as fixture:
                _ = only_admitted(fixture.server.handle_request(fixture.request(need=GIB)))
                fixture.allow_next_start()
                if pressure:
                    fixture.hold_starts()
                else:
                    fixture.free(2 * GIB)
                self.assertIsInstance(self.mac_takes_the_run_after_a_natedev_wait(fixture),
                                      records.MemoryPressure if pressure else records.NeedsMemory)

    def test_a_full_natedev_gpu_slot_never_keeps_a_free_mac_from_a_run_that_allows_it(self) -> None:
        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.fixture.gpu_tests=1\n")
            _ = only_admitted(fixture.server.handle_request(fixture.request(need=GIB)))
            fixture.allow_next_start()
            self.assertEqual(self.mac_takes_the_run_after_a_natedev_wait(fixture), records.GpuSlotWait(1, 1))

    def test_a_natedev_build_hold_never_keeps_a_free_mac_from_a_run_that_allows_it(self) -> None:
        with PlacementFixture() as fixture:
            def hold_natedev(request: wire.PlacementRequest) -> wire.PlacementRequest:
                # The local candidate is first, so this is the natedev build hold reading.
                _ = publish_candidate(fixture, request, placement.TemporaryExclusion("blocked"))
                return request

            cause = self.mac_takes_the_run_after_a_natedev_wait(fixture, hold_natedev)
            assert isinstance(cause, wire.PlacementResourceWait), cause
            self.assertEqual((cause.resource, cause.reason), ("natedev", "blocked"))

    def test_an_occupied_natedev_cargo_folder_never_keeps_a_free_mac_from_a_run_that_allows_it(self) -> None:
        with PlacementFixture() as fixture:
            folder = fixture.root / "target"
            granted, = fixture.connect(with_cargo_folder(local_cargo_request(fixture), str(folder))).replies()
            assert isinstance(granted, wire.LocalPlacementGranted), granted
            fixture.allow_next_start()

            def same_folder(request: wire.PlacementRequest) -> wire.PlacementRequest:
                return replace(request, constraints=replace(request.constraints,
                                                            cargo_folder=placement.CargoFolder(folder)))

            self.assertIsInstance(self.mac_takes_the_run_after_a_natedev_wait(fixture, same_folder),
                                  placement.CargoFolderWait)


class RepositoryIdentityTests(unittest.TestCase):
    """The service reads the repository identity of a worktree once and again only after a Git config change."""

    def test_two_passes_read_git_once_and_a_changed_config_reads_it_again(self) -> None:
        with TemporaryDirectory() as folder:
            worktree = Path(folder) / "repo"
            _ = subprocess.run(["git", "init", "-q", str(worktree)], check=True)
            _ = subprocess.run(["git", "-C", str(worktree), "remote", "add", "origin",
                                "git@github.com:example/repo.git"], check=True)
            identities = service.RepositoryIdentities()
            with mock.patch.object(claim_state, "mac_repository_identity",
                                   wraps=claim_state.mac_repository_identity) as read:
                first = identities.mac_identity(str(worktree))
                second = identities.mac_identity(str(worktree))
                self.assertEqual(read.call_count, 1)
                self.assertEqual(first, second)
                _ = subprocess.run(["git", "-C", str(worktree), "remote", "set-url", "origin",
                                    "git@github.com:example/renamed.git"], check=True)
                third = identities.mac_identity(str(worktree))
            self.assertEqual(read.call_count, 2)
            self.assertIsInstance(third, claim_state.MacMirrorIdentity)
            self.assertNotEqual(first, third)

    def test_a_changed_lender_config_reads_the_identity_again(self) -> None:
        with TemporaryDirectory() as folder:
            lender = Path(folder) / "repo"
            borrower = Path(folder) / "copy"
            _ = subprocess.run(["git", "init", "-q", str(lender)], check=True)
            _ = subprocess.run(["git", "-C", str(lender), "remote", "add", "origin",
                                "git@github.com:example/repo.git"], check=True)
            _ = subprocess.run(["git", "-C", str(lender), "commit", "-q", "--allow-empty", "-m", "start"], check=True,
                               env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
            _ = subprocess.run(["git", "clone", "-q", "--shared", str(lender), str(borrower)], check=True)
            identities = service.RepositoryIdentities()
            with mock.patch.object(claim_state, "mac_repository_identity",
                                   wraps=claim_state.mac_repository_identity) as read:
                first = identities.mac_identity(str(borrower))
                _ = subprocess.run(["git", "-C", str(lender), "remote", "set-url", "origin",
                                    "git@github.com:example/renamed.git"], check=True)
                second = identities.mac_identity(str(borrower))
            self.assertEqual(read.call_count, 2)
            self.assertNotEqual(first, second)

    def test_a_changed_included_config_reads_the_identity_again(self) -> None:
        with TemporaryDirectory() as folder:
            worktree = Path(folder) / "repo"
            _ = subprocess.run(["git", "init", "-q", str(worktree)], check=True)
            included = Path(folder) / "origin.config"
            _ = included.write_text('[remote "origin"]\n\turl = git@github.com:example/repo.git\n', encoding="utf-8")
            _ = subprocess.run(["git", "-C", str(worktree), "config", "include.path", str(included)], check=True)
            identities = service.RepositoryIdentities()
            with mock.patch.object(claim_state, "mac_repository_identity",
                                   wraps=claim_state.mac_repository_identity) as read:
                first = identities.mac_identity(str(worktree))
                self.assertEqual(identities.mac_identity(str(worktree)), first)
                _ = included.write_text('[remote "origin"]\n\turl = git@github.com:example/other-name.git\n',
                                        encoding="utf-8")
                second = identities.mac_identity(str(worktree))
            self.assertEqual(read.call_count, 2)
            self.assertNotEqual(first, second)


class PassGapTests(unittest.TestCase):
    """Socket requests in one pass gap share the next pass and get their replies from it."""

    def gap_fixture(self, fixture: AdmissionFixture) -> None:
        fixture.configure(min_pass_gap_seconds=0.25)
        _ = fixture.run_pass()

    def test_placement_requests_in_one_gap_share_the_next_pass(self) -> None:
        with PlacementFixture() as fixture:
            self.gap_fixture(fixture)
            requests = [placement_request(fixture) for _ in range(2)]
            for request in requests:
                _ = publish_candidate(fixture, request)
            peers = [fixture.connect(request) for request in requests]
            with mock.patch.object(fixture.server, "run_pass", wraps=fixture.server.run_pass) as passes:
                self.assertEqual(peers[0].replies(), [])
                self.assertEqual([item.request.episode for item in fixture.server.parked_placements],
                                 [request.episode for request in requests])
                self.assertEqual(passes.call_count, 0)
                fixture.clock.advance(0.25)
                replies = [peer.replies() for peer in peers]
                self.assertEqual(passes.call_count, 1)
            for reply in replies:
                self.assertEqual(len(reply), 1, reply)
                self.assertIsInstance(reply[0], wire.Assignment | wire.PlacementWait)
            self.assertFalse(fixture.server.parked_placements)

    def test_one_loop_turn_answers_the_query_first_and_runs_one_pass_for_all_placements(self) -> None:
        with PlacementFixture() as fixture:
            self.gap_fixture(fixture)
            fixture.clock.advance(0.25)
            requests = [placement_request(fixture) for _ in range(2)]
            for request in requests:
                _ = publish_candidate(fixture, request)
            peers = [fixture.connect(request) for request in requests]
            view = fixture.connect(wire.ViewRequest())
            view_answered_before_pass: list[bool] = []
            run_pass = fixture.server.run_pass

            def checked_pass() -> gate.PassResult | gate.UnusableAdmissionConfiguration:
                view_answered_before_pass.append(bool(select.select([view.socket], [], [], 0)[0]))
                return run_pass()

            with mock.patch.object(fixture.server, "run_pass", side_effect=checked_pass):
                fixture.server.run_once(0)
            self.assertEqual(view_answered_before_pass, [True])
            view_reply, = view.replies()
            self.assertIsInstance(view_reply, wire.ViewReply)
            for peer in peers:
                reply, = peer.replies()
                self.assertIsInstance(reply, wire.Assignment | wire.PlacementWait)
            self.assertFalse(fixture.server.parked_placements)

    def test_a_closed_connection_drops_its_parked_placement(self) -> None:
        with PlacementFixture() as fixture:
            self.gap_fixture(fixture)
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            peer = fixture.connect(request)
            self.assertEqual(peer.replies(), [])
            self.assertEqual(len(fixture.server.parked_placements), 1)
            peer.close()
            fixture.server.run_once(0)
            self.assertFalse(fixture.server.parked_placements)
            fixture.clock.advance(0.25)
            fixture.server.run_once(0)
            self.assertFalse(fixture.server.connections)

    def test_an_admission_in_the_gap_gets_its_grant_at_the_next_pass(self) -> None:
        with AdmissionFixture() as fixture:
            self.gap_fixture(fixture)
            peer = fixture.connect(fixture.request())
            self.assertEqual(peer.replies(), [])
            fixture.clock.advance(0.25)
            _ = only_admitted(peer.replies())

    def test_a_request_without_a_connection_gets_its_reply_at_once(self) -> None:
        with PlacementFixture() as fixture:
            self.gap_fixture(fixture)
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            _ = assignment_for(fixture, request)
            self.assertFalse(fixture.server.parked_placements)
