"""Test first-step admission and handoff."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.aws_target import style_tools
from scripts.aws_target.cloud_gate_test_support import fixture_pack
from scripts.build_hold import build_hold
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_records as records, execution_identity, memory_feed, queue_place
from scripts.build_queue import admission_client as client, admission_protocol as wire, admission_wire, first_step, placement
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_targets import gate_targets, target_config
from scripts.buildlog import treekey
from scripts.build_queue.placement_test_support import (
    SCALER_TARGET_NAME, PlacementFixture, adopt_assignment, assignment_for, consume_permission,
    gate_names, local_candidate, mac_linux_candidate, placement_request, publish_candidate, read_aws_gate_evidence,
    register_scaler, scaler_gate_request,
)
from scripts.copies import copies
from scripts.production import gate
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES
from scripts.lib import build_folders, conf
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.checkout_test_support import copy_test_runner
from scripts.lib.git_test_support import commit_repository
from scripts.lib.build_steps import (
    CLAIM_FAILURE_SUFFIX, GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS,
    command_job,
)
from scripts.mac_test import claim_state
from scripts.message.session_send_test_support import forbid_real_sender
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.build_queue.admission_test_support import FakeClock, GIB
from scripts.lint.memory_test_support import write_config_fixture, write_pressure_reading


GATE_COMMAND = ("python3", "scripts/production/gate.py", "--tests-only")
MODULE_GATE_COMMAND = (*GATE_COMMAND[:2], "--affected", "--module", "lib/test_infrastructure.py")
PROGRAM_GRANT = wire.Admitted("program", 1, "test", "", "", {})


def setUpModule() -> None:
    forbid_real_sender()


def forbid_admission_calls() -> AbstractContextManager[object]:
    """Fail at once when a test with mocked placement reaches an admission socket."""
    return mock.patch.object(client, "_call", side_effect=AssertionError("unmocked admission service call"))


def gate_source(fixture: PlacementFixture, repository: str, *, enabled: str = "on") -> Path:
    """Give the gate a private registry and repository origin."""
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        "targets=mac-linux,natedev,mac\n"
        + f"enabled.mac-linux={enabled}\n")
    _ = write_config_fixture(fixture.root / "mac_linux.conf",
        "ssh.hops=fixture-mac fixture-guest\nguest.user=fixture\n")
    source = fixture.root / (".claude" if repository == "claude_commands" else repository)
    source.mkdir()
    if repository == 'claude_commands':
        state = target_config.ssh_target_state_directory('aws')
        assert state.resolve().is_relative_to(fixture.root.resolve())
        _ = fixture_pack(state, repo=source)
    for command in (("init", "-q"), ("add", "."), ("remote", "add", "origin", f"https://example.invalid/{repository}.git"),
                    ("-c", "user.name=Gate Fixture", "-c", "user.email=gate@example.invalid",
                     "commit", "-q", "--allow-empty", "-m", "fixture")):
        _ = subprocess.run(("git", "-C", str(source), *command), capture_output=True,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
    return source


class FirstStepTests(unittest.TestCase):
    def test_gate_placement_explains_a_final_refusal(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            for reason, cause in (
                    ("repo", "the target does not support this repository"),
                    ("off", "the target is off"),
                    ("repo; off; repo", "the target does not support this repository and the target is off"),
                    ("linux_only", "this step runs only on Linux"),
                    ("command", "the target does not support this command"),
                    ("no_tests", "no test matched on the target"),
                    ("local_flag", "the command requires a local run")):
                refusal = wire.DispatchStatus(placement.UnknownAssignment("gate", ""), placement.ClosedAssignment(reason),
                    placement.NoLaunchPermission(reason), reason, placement.DoNotRetry(reason))
                with (self.subTest(reason), forbid_admission_calls(),
                      mock.patch.object(queue_place, "wait_for_placement", return_value=refusal),
                      self.assertRaises(first_step.FirstStepRefused) as caught,
                      first_step.admitted_run(GATE_COMMAND, source, targets=gate_names(("natedev",)))):
                    self.fail("The queue refused the gate")
                self.assertEqual(str(caught.exception),
                    f"The queue cannot place the gate because {cause}. "
                    + "Check the command and target settings before you retry the gate.")

    def test_disabled_scaler_still_prepares_before_placement(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, 'claude_commands')
            cloud = register_scaler(fixture)
            with (mock.patch.object(gate_targets, 'scaler_gate_exclusion', return_value='off'),
                  mock.patch.object(style_tools, 'pack', side_effect=ValueError('fixture failure')) as build,
                  mock.patch.object(first_step, '_placement_grant', side_effect=RuntimeError('placement')),
                  mock.patch('sys.stderr.write') as report,
                  self.assertRaisesRegex(RuntimeError, 'placement'),
                  first_step.admitted_run(GATE_COMMAND, source, targets=gate_names((cloud.destination.target,)))):
                self.fail('The fixture stops at placement')
            build.assert_called_once()
            self.assertIn('fixture failure', str(report.call_args_list))

    def test_style_build_failure_stops_placement(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, 'claude_commands')
            cloud = register_scaler(fixture)
            with (mock.patch.object(gate_targets, 'scaler_gate_exclusion', return_value=''),
                  mock.patch.object(style_tools, 'pack', side_effect=ValueError('cargo-style build failed: fixture')) as build,
                  mock.patch.object(first_step, '_placement_grant') as place,
                  self.assertRaisesRegex(first_step.FirstStepRefused, 'cargo-style build failed: fixture') as refused,
                  first_step.admitted_run(GATE_COMMAND, source, targets=gate_names((cloud.destination.target,)))):
                self.fail('The gate ran without its pack')
            self.assertEqual(refused.exception.exit_code, 1)
            build.assert_called_once()
            place.assert_not_called()

    def test_late_settlement_reply_uses_placement_control(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            destination = register_scaler(fixture).destination
            assignment = placement.PlacementAssignment(request.episode, "a", destination,
                request.constraints.source_key, request.owner, request.constraints.session, request.since)

            def late_reply(_connection: object, _pending: bytearray, deadline: float) -> bytes:
                fixture.clock.advance(1)
                if fixture.clock.monotonic() >= deadline:
                    raise TimeoutError("the short query expired")
                return wire.encode_reply(wire.Ok()).encode()

            fixture.configure(query_timeout_seconds=0.5)
            with (mock.patch.object(client, "CLOCK", fixture.clock),
                  mock.patch.object(client, "_connect", return_value=nullcontext(mock.Mock())),
                  mock.patch.object(client, "_line", side_effect=late_reply)):
                client.request_settlement(wire.SettlementRequest(assignment))

    def test_scaler_replacement_ignores_the_app_launch_wait_limit(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            cloud = register_scaler(fixture)

            def grant(request: wire.PlacementRequest) -> wire.Assignment:
                return wire.Assignment(placement.PlacementAssignment(request.episode, str(place.call_count),
                    cloud.destination, request.constraints.source_key, request.owner,
                    request.constraints.session, request.since))

            with (mock.patch.dict(os.environ, {"BUILDLOG_MEM_WAIT_LIMIT_S": "0"}),
                  mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant) as place,
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  forbid_admission_calls()):
                with first_step.admitted_run(GATE_COMMAND, source) as admitted:
                    assignment = client.read_assignment(admitted.assignment_file).assignment
                    refusal = wire.ClaimFailure("capacity", assignment, "no capacity")
                    report = admitted.assignment_file.with_name(admitted.assignment_file.name + CLAIM_FAILURE_SUFFIX)
                    _ = report.write_text(wire.encode_request(refusal))
                    reply = wire.DispatchStatus(assignment, placement.CurrentAssignment(),
                        placement.PermissionAvailable(), retry=placement.RetryAt(0))
                    run = mock.Mock(side_effect=[subprocess.CompletedProcess(GATE_COMMAND, GATE_PRELAUNCH_REFUSED_STATUS),
                                                 subprocess.CompletedProcess(GATE_COMMAND, 0)])
                    with mock.patch.object(client, "claim_failure", return_value=reply) as claim:
                        result = admitted.run_gate(run)
                    claim.assert_called_once_with(refusal)
                    self.assertEqual(place.call_count, 2)
                    self.assertEqual(place.call_args_list[0], place.call_args_list[1])
                    self.assertEqual(run.call_count, 2)
                    self.assertEqual(result.returncode, 0)

    def test_an_affected_gate_selects_its_tests_before_the_place_request(self) -> None:
        affected_gate = (*GATE_COMMAND[:2], "--affected")
        for name, command, status, selects in (("affected", affected_gate, 0, True), ("failed selection", affected_gate, 3, True),
                                               ("all modules", (*affected_gate, "--full"), 0, False),
                                               ("tests only", GATE_COMMAND, 0, False)):
            with self.subTest(name), PlacementFixture() as fixture:
                source = gate_source(fixture, "claude_commands")
                cloud = register_scaler(fixture)
                program = source / "scripts/production/early_selection.py"
                program.parent.mkdir(parents=True)
                _ = program.write_text("fixture\n")
                shim = source / "scripts/lib/py"
                shim.parent.mkdir()
                _ = shim.write_text(f'#!/bin/sh\nprintf "%s " "$PWD" "$@" > "$4.early-selection"\nexit {status}\n')
                shim.chmod(0o700)
                assignment_file = fixture.root / "assignment.json"
                saved = first_step.early_selection_file(assignment_file)
                seen: list[str] = []

                def grant(request: wire.PlacementRequest) -> wire.Assignment:
                    seen.append(saved.read_text() if saved.exists() else "")
                    return wire.Assignment(placement.PlacementAssignment(request.episode, "1", cloud.destination,
                        request.constraints.source_key, request.owner, request.constraints.session, request.since))

                with (mock.patch.object(records, "process_start_time", return_value="123"),
                      mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                      mock.patch.object(first_step, "_placement_grant", side_effect=grant),
                      mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                      forbid_admission_calls(),
                      first_step.admitted_run(command, source) as admitted):
                    self.assertIsInstance(admitted.grant, first_step.OwnedGatePlacement)
                self.assertEqual(seen, [f"{source} -m scripts.production.early_selection {source} {assignment_file} "
                                        if selects else ""])

    def test_copies_run_hana_gate_keeps_unassigned_route(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "hana")
            script = source / "gate.py"
            _ = script.write_text("import os\nassert 'BUILDLOG_PLACEMENT_FILE' not in os.environ\n")
            with (mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(source)),
                  mock.patch.object(copies, "commit_at", return_value="fixture-tip"),
                  mock.patch.object(copies, "standing", return_value=nullcontext(source)),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(queue_place, "request_place", return_value=PROGRAM_GRANT) as program,
                  mock.patch.object(queue_place, "release_place", return_value=wire.Ok()),
                  mock.patch.object(first_step, "_placement_grant", side_effect=AssertionError("Hana placement")),
                  forbid_admission_calls()):
                self.assertEqual(copies.main(["run", "--repo", str(source), "--commit", "HEAD", "--", "python3", str(script),
                                              "--tests-only"]), 0)
                program.assert_called_once()

    def test_gate_refuses_when_proc_is_missing(self) -> None:
        with (tempfile.TemporaryDirectory() as temporary,
              mock.patch.dict(os.environ, clear=True),
              mock.patch.object(records, "process_start_time", return_value=None) as process_start):
            source = Path(temporary)
            proc = source / "proc"
            with mock.patch.object(first_step, "PROC_ROOT", proc):
                with (self.assertRaisesRegex(first_step.FirstStepRefused,
                                             r"^gate\.py runs only on Linux; this host has no /proc$"),
                      first_step.admitted_run(GATE_COMMAND, source, place_unnamed_gate=False)):
                    self.fail("The gate received admission without /proc")
                process_start.assert_not_called()

                proc.mkdir()
                with (self.assertRaisesRegex(first_step.FirstStepRefused,
                                             r"^the command has no live process identity$"),
                      first_step.admitted_run(GATE_COMMAND, source, place_unnamed_gate=False)):
                    self.fail("The gate received admission without a live process identity")
                process_start.assert_called_once_with(os.getpid())

    def test_an_unplaced_named_module_run_goes_to_aws_while_the_natedev_lane_is_0(self) -> None:
        # The py -c form of gate.run_named_modules has no place and no parent; the queue picks AWS (List 2602, 2754).
        from scripts.aws_target import ledger as aws_ledger
        from scripts.aws_target.ledger_test_support import account_fixture_path, install_aws_fixture_settings, install_cost_settings
        from scripts.build_queue import admission_service as service
        from scripts.build_queue.placement_test_support import ManualEvidenceWorker
        from scripts.production import gate

        real_run = subprocess.run
        replies: list[tuple[wire.PlacementRequest, wire.Assignment]] = []
        provider = mock.Mock(spec=service.CloudGateProvider, reconcile_dispatch=mock.Mock())
        with (PlacementFixture(private_child_starts=True) as fixture,
              mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker),
              mock.patch.object(service, "scaler_provider", return_value=provider)):
            source = gate_source(fixture, "claude_commands", enabled="off")
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.claude_commands=0\n")
            install_aws_fixture_settings(fixture.root)
            install_cost_settings(account_fixture_path(fixture.root))
            _ = register_scaler(fixture)
            book = aws_ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
            book.record_inventory(aws_ledger.ResourceInventory(int(fixture.clock.now()), (), "fixture", builder_removed=True))

            def grant(request: wire.PlacementRequest) -> wire.Assignment:
                _ = publish_candidate(fixture, request)
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.Assignment), reply
                replies.append((request, reply))
                return reply

            def gate_step(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                if "gate-step" not in argv:
                    return cast(subprocess.CompletedProcess[str], real_run(argv, **options))  # pyright: ignore[reportCallIssue, reportArgumentType]
                with first_step.admitted_run(argv[argv.index("--") + 1:], source) as admitted:
                    self.assertIsInstance(admitted.grant, first_step.GatePlacement)
                return subprocess.CompletedProcess(argv, 0)

            with (mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant),
                  mock.patch.object(queue_place, "request_place", side_effect=AssertionError("plain memory admission")),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  mock.patch.object(gate, "outer_reservation", return_value=client.NoOuterReservation()),
                  mock.patch.object(subprocess, "run", side_effect=gate_step),
                  forbid_admission_calls()):
                _ = os.environ.pop("BUILDLOG_PLACEMENT_FILE", None)
                run = gate.run_named_modules(source, ["fixture/test_ok.py"], gate.SuiteMode.GATE)
            self.assertTrue(run.passed)
            request, reply = replies[-1]
            self.assertEqual(reply.assignment.destination.target, SCALER_TARGET_NAME)
            # The gate keeps the registered targets so a later pass can read a switch or lane change.
            self.assertEqual([candidate.destination.target for candidate in request.constraints.candidates],
                             [SCALER_TARGET_NAME, "mac-linux", "natedev"])

    def test_hand_gate_uses_default_targets_despite_the_caller_environment(self) -> None:
        from scripts.production import gate

        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            cloud = register_scaler(fixture)
            copy_test_runner(source)
            _ = (source / ".gitignore").write_text("__pycache__/\n")
            _ = commit_repository(source, "Install the gate test runner")
            environment = {key: value for key, value in os.environ.items()
                           if key not in (*CALLER_RUN_VARIABLES, "GATE_PARENT_PID", client.RESERVED_STEP_ENV)}
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(source)),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant",
                                    side_effect=first_step.FirstStepRefused("Fixture received the request")) as submit,
                  forbid_admission_calls()):
                self.assertEqual(gate.main(["--tests-only", "--repo", str(source)]), 2)
            submit.assert_called_once()
            request, = cast(tuple[wire.PlacementRequest], submit.call_args.args)
            self.assertEqual(request.constraints.candidates, (cloud, mac_linux_candidate(), local_candidate(fixture)))

    def test_gate_modes_submit_one_default_request(self) -> None:
        self.check_gate_mode_candidates(register_aws=True)

    def test_gate_without_scaler_registration_requests_slice_one_targets(self) -> None:
        self.check_gate_mode_candidates(register_aws=False)

    def test_named_gate_submits_each_explicit_target(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            cloud = register_scaler(fixture)
            local = local_candidate(fixture)
            command = (*GATE_COMMAND[:2], "--tests-only", "--module=lib/test_gate.py")

            def grant(request: wire.PlacementRequest) -> wire.LocalPlacementGranted:
                assignment = placement.PlacementAssignment(request.episode, "named-gate", local.destination,
                    request.constraints.source_key, request.owner, request.constraints.session, request.since)
                return wire.LocalPlacementGranted(assignment, PROGRAM_GRANT)

            with (mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  first_step.admitted_run(command, source, targets=gate_names((cloud.destination.target, "mac-linux", "natedev")))
                  as admitted):
                owned = admitted.grant
                assert isinstance(owned, first_step.OwnedGatePlacement)
                self.assertEqual(owned.request.constraints.candidates, (cloud, mac_linux_candidate(), local))

    def test_standalone_module_and_nightly_gates_offer_the_same_targets(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            cloud = register_scaler(fixture)
            local = local_candidate(fixture)

            def grant(request: wire.PlacementRequest) -> wire.LocalPlacementGranted:
                assignment = placement.PlacementAssignment(request.episode, "attempt", local.destination,
                    request.constraints.source_key, request.owner, request.constraints.session, request.since)
                return wire.LocalPlacementGranted(assignment, PROGRAM_GRANT)

            with (mock.patch.dict(os.environ, {"BUILDLOG_RESERVED_STEP": ""}),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant) as submit,
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  forbid_admission_calls()):
                named = (*GATE_COMMAND, "--module=lib/test_gate.py")
                nightly = (*GATE_COMMAND[:2], "--types-only", "--merge-branch", "main", "--unit", "fixture")
                candidates = (cloud, mac_linux_candidate(), local)
                names = tuple(candidate.destination.target for candidate in candidates)
                # A request offers every target; the queue applies AWS first at each pass (List 2521).
                for command in (named, nightly):
                    with self.subTest(command=command):
                        submit.reset_mock()
                        with first_step.admitted_run(command, source) as admitted:
                            grant_for_gate = admitted.grant
                            assert isinstance(grant_for_gate, first_step.OwnedGatePlacement)
                            self.assertEqual(grant_for_gate.grant.assignment.destination, local.destination)
                            self.assertEqual(grant_for_gate.request.constraints.candidates, candidates)
                        submit.assert_called_once()
                        with first_step.admitted_run(command, source, targets=gate_names(names)) as admitted:
                            mixed_grant = admitted.grant
                            assert isinstance(mixed_grant, first_step.OwnedGatePlacement)
                            self.assertEqual(mixed_grant.request.constraints.candidates, candidates)
                        self.assertEqual(submit.call_count, 2)
                promote = (*GATE_COMMAND[:2], "--promote-only", "--merge-branch", "main")
                with self.assertRaisesRegex(first_step.FirstStepRefused, "--promote-only runs only on natedev"):
                    with first_step.admitted_run(promote, source, targets=gate_names(names[:-1])):
                        self.fail("A remote-only promotion request was accepted")

    def test_types_placement_refreshes_the_reservation_from_the_gate_state(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            _ = write_config_fixture(fixture.root / "gate.conf", "type_checker_heap_mib=7168\n")
            peaks = Path(os.environ["GATE_STATE_DIR"]) / "types_peak_mib.json"
            peaks.parent.mkdir(parents=True, exist_ok=True)
            _ = peaks.write_text('{"scripts": 4500, "other": 10000}')
            local = local_candidate(fixture)

            def grant(request: wire.PlacementRequest) -> wire.LocalPlacementGranted:
                assignment = placement.PlacementAssignment(request.episode, "attempt", local.destination,
                    request.constraints.source_key, request.owner, request.constraints.session, request.since)
                return wire.LocalPlacementGranted(assignment, PROGRAM_GRANT)

            with (mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: ""}),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  mock.patch.object(client, "CLOCK", fixture.clock),
                  forbid_admission_calls()):
                command = (*GATE_COMMAND[:2], "--types-only", "--merge-branch", "main")
                with first_step.admitted_run(command, source, targets=gate_names(("natedev",))) as admitted:
                    owned = admitted.grant
                    assert isinstance(owned, first_step.OwnedGatePlacement)
                    request = owned.request
                    assert isinstance(request.local, wire.LocalAdmissionContext)
                    self.assertEqual(request.local.argv, ("gate", "--type-dirs", "scripts"))
                    self.assertEqual(request.profile.peak.bytes, 7424 * (records.GIB // 1024))

                    _ = peaks.write_text('{"scripts": 7000, "other": 10000}')
                    fixture.clock.advance(records.read_memory_config().policy.timing.estimate_refresh_seconds + 1)
                    refreshed = queue_place.refreshed_placement(request, request.local)
                    self.assertEqual(refreshed.profile.peak.bytes, 8400 * (records.GIB // 1024))

    def check_gate_mode_candidates(self, *, register_aws: bool) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            local = local_candidate(fixture)
            # A request offers every target; the queue applies AWS first at each pass (List 2521).
            expected = ((register_scaler(fixture),) if register_aws else ()) + (mac_linux_candidate(), local)
            requests: list[wire.PlacementRequest] = []
            wait_for_grant = cast(Callable[[wire.PlacementRequest], wire.Assignment | wire.LocalPlacementGranted],
                                  getattr(first_step, "_placement_grant"))

            def grant(request: wire.PlacementRequest) -> wire.Assignment:
                requests.append(request)
                return wire.Assignment(placement.PlacementAssignment(request.episode, str(len(requests)),
                    request.constraints.candidates[0].destination, request.constraints.source_key, request.owner,
                    request.constraints.session, request.since))

            with (mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant", side_effect=grant),
                  mock.patch.object(queue_place, "request_place", side_effect=AssertionError("plain memory admission")),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  forbid_admission_calls()):
                for options in ((), ("--affected",), ("--tests-only",)):
                    command = (*GATE_COMMAND[:2], *options)
                    with first_step.admitted_run(command, source) as admitted:
                        self.assertIsInstance(admitted.grant, first_step.GatePlacement)
                    self.assertEqual(requests[-1].constraints.candidates, expected)
                self.assertEqual(len(requests), 3)
                script = source / "gate.py"
                _ = script.write_text("raise SystemExit(0)\n")
                self.assertEqual(copies.main(["gate-step", "--repo", str(source), "--",
                                             "python3", str(script), "--tests-only"]), 0)
                self.assertEqual(len(requests), 4)
                self.assertEqual(requests[-1].constraints.candidates, expected)
                with first_step.admitted_run(GATE_COMMAND, source, targets=gate_names(("natedev",))) as admitted:
                    self.assertIsInstance(admitted.grant, first_step.GatePlacement)
                self.assertEqual(len(requests), 5)
                self.assertEqual(requests[-1].constraints.candidates, (local_candidate(fixture),))
                with first_step.admitted_run(GATE_COMMAND, source) as outer:
                    outer.handoff(source)
                    saved = outer.grant
                    assert isinstance(saved, first_step.OwnedGatePlacement)
                    sidecar = str(fixture.root / "placement.cgroup")
                    self.assertEqual(os.environ["BUILDLOG_PLACEMENT_SIDECAR"], sidecar)
                    assigned = saved.grant.assignment
                    status = admission_wire.KnownPlacementStatus(assigned, placement.CurrentAssignment(),
                        placement.NoProviderClaim())
                    owner = build_hold.ProcessIdentity(assigned.owner.pid, assigned.owner.start_time)
                    with (mock.patch.object(build_hold, "caller_processes", return_value={owner}),
                          mock.patch.object(client, "placement_status",
                                            return_value=admission_wire.PlacementStatusReply(status))):
                        with first_step.admitted_run(GATE_COMMAND, source) as attached:
                            self.assertEqual(attached.grant, first_step.InheritedGatePlacement(saved.grant))
                            self.assertEqual(attached.assignment_file, outer.assignment_file)
                            attached.handoff(source)
                            self.assertEqual(os.environ["BUILDLOG_PLACEMENT_SIDECAR"], sidecar)
                        different_source = fixture.root / "different-checkout"
                        with (mock.patch.object(treekey, "read_tree_key", return_value="different-key"),
                              self.assertRaisesRegex(first_step.FirstStepRefused, "source")):
                            with first_step.admitted_run(GATE_COMMAND, different_source):
                                self.fail("the wrapper assignment accepted a different source")
                self.assertEqual(len(requests), 6)
                if register_aws:
                    registry = fixture.root / "build_targets.conf"
                    for key, disabled in ((f"enabled.{SCALER_TARGET_NAME}", "off"),
                                          (f"lanes.{SCALER_TARGET_NAME}.claude_commands", "0")):
                        original_value = conf.read(registry).text(key)
                        _ = write_config_fixture(registry, f"{key}={disabled}\n")
                        # A switched-off scaler stays in the request; the queue reads the switch at each pass.
                        self.assertEqual(first_step.gate_targets(GATE_COMMAND, source).names,
                                         (SCALER_TARGET_NAME, "mac-linux", "natedev"))
                        _ = write_config_fixture(registry, f"{key}={original_value}\n")
                    for exit_code, notice, reason in (
                            (GATE_PRELAUNCH_REFUSED_STATUS, "no capacity", "no capacity"),
                            (GATE_PRELAUNCH_REFUSED_STATUS, "AWS gate took no run. The Spot interruption retry limit is reached",
                             "The Spot interruption retry limit is reached"),
                            (GATE_UNSETTLED_LAUNCH_STATUS, "no capacity", "no capacity"),
                            (GATE_MACHINE_FAILURE_STATUS, "no capacity", "no capacity")):
                        with (self.subTest(exit_code=exit_code, reason=reason),
                              first_step.admitted_run(GATE_COMMAND, source) as admitted):
                            admitted.handoff(source)
                            original = client.read_assignment(admitted.assignment_file).assignment
                            self.assertEqual(original.destination.provider, "scaler")
                            refusal = wire.ClaimFailure("decline", original, notice)
                            report = admitted.assignment_file.with_name(admitted.assignment_file.name + CLAIM_FAILURE_SUFFIX)
                            _ = report.write_text(admission_wire.encode_request(refusal))
                            settled = wire.DispatchStatus(original, placement.ClosedAssignment(reason),
                                placement.PermissionAvailable(), retry=placement.RetryAt(fixture.clock.now() + 180))
                            return_codes = iter((exit_code, 0))

                            def run_attempt() -> subprocess.CompletedProcess[str]:
                                self.assertEqual(os.environ.pop("BUILDLOG_PLACEMENT_SIDECAR"), sidecar)
                                return subprocess.CompletedProcess(GATE_COMMAND, next(return_codes))

                            run = mock.Mock(side_effect=run_attempt)
                            with (mock.patch.object(client, "claim_failure", return_value=settled) as decline,
                                  mock.patch.object(client, "request_settlement") as settle):
                                self.assertEqual(admitted.run_gate(run).returncode, 0)
                            self.assertEqual(requests[-2], requests[-1])
                            local = requests[-1].local
                            assert isinstance(local, wire.LocalAdmissionContext)
                            self.assertEqual(local.sidecar, sidecar)
                            self.assertEqual(run.call_count, 2)
                            self.assertEqual(decline.call_count, int(exit_code == GATE_PRELAUNCH_REFUSED_STATUS))
                            if exit_code != GATE_PRELAUNCH_REFUSED_STATUS:
                                settle.assert_called_once()
                                sent = cast(object, settle.call_args.args[0])
                                assert isinstance(sent, wire.SettlementRequest)
                                self.assertEqual(sent.assignment, original)
                            else:
                                settle.assert_not_called()
                            if exit_code != GATE_PRELAUNCH_REFUSED_STATUS:
                                could_not_settle = wire.AdmissionUnavailable("the queue is unavailable")
                                run = mock.Mock(return_value=subprocess.CompletedProcess(GATE_COMMAND, exit_code))
                                with mock.patch.object(client, "request_settlement", side_effect=could_not_settle):
                                    blocked = admitted.run_gate(run)
                                self.assertEqual(blocked.returncode, exit_code)
                                self.assertIn("launch settlement", blocked.stderr)
                                run.assert_called_once()

                    with first_step.admitted_run(GATE_COMMAND, source) as admitted:
                        admitted.handoff(source)
                        original = client.read_assignment(admitted.assignment_file).assignment
                        refusal = wire.ClaimFailure("last-decline", original, "no capacity")
                        report = admitted.assignment_file.with_name(admitted.assignment_file.name + CLAIM_FAILURE_SUFFIX)
                        _ = report.write_text(admission_wire.encode_request(refusal))
                        settled = wire.DispatchStatus(original, placement.ClosedAssignment(refusal.reason),
                            placement.PermissionAvailable(), retry=placement.RetryAt(0))
                        exhausted = wire.DispatchStatus(placement.UnknownAssignment(original.episode, ""),
                            placement.ClosedAssignment(refusal.reason), placement.NoLaunchPermission(refusal.reason),
                            refusal.reason, placement.DoNotRetry(refusal.reason))
                        run = mock.Mock(return_value=subprocess.CompletedProcess(GATE_COMMAND, GATE_PRELAUNCH_REFUSED_STATUS))
                        with (mock.patch.object(client, "claim_failure", return_value=settled),
                              mock.patch.object(first_step, "_placement_grant", side_effect=wait_for_grant),
                              mock.patch.object(queue_place, "wait_for_placement", return_value=exhausted)):
                            result = admitted.run_gate(run)
                        self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS)
                        self.assertEqual(result.stderr, "Gate placement blocked. no capacity\n")
                        run.assert_called_once()

                    with first_step.admitted_run(GATE_COMMAND, source) as admitted:
                        admitted.handoff(source)
                        original = client.read_assignment(admitted.assignment_file).assignment
                        reason = "AWS gate took no run. image or stack is absent"
                        refusal = wire.ClaimFailure("aws-closed", original, reason)
                        report = admitted.assignment_file.with_name(admitted.assignment_file.name + CLAIM_FAILURE_SUFFIX)
                        _ = report.write_text(admission_wire.encode_request(refusal))
                        # A fixed AWS refusal lets the queue decide whether another target can take the gate.
                        closed = wire.DispatchStatus(original, placement.ClosedAssignment(reason),
                            placement.PermissionAvailable(), retry=placement.DoNotRetry(reason))
                        exhausted = wire.DispatchStatus(placement.UnknownAssignment(original.episode, ""),
                            placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason),
                            "no machine is left", placement.DoNotRetry(reason))
                        run = mock.Mock(return_value=subprocess.CompletedProcess(GATE_COMMAND, GATE_PRELAUNCH_REFUSED_STATUS))
                        with (mock.patch.object(client, "claim_failure", return_value=closed),
                              mock.patch.object(first_step, "_placement_grant", side_effect=wait_for_grant),
                              mock.patch.object(queue_place, "wait_for_placement", return_value=exhausted) as place):
                            result = admitted.run_gate(run)
                        place.assert_called_once()
                        self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS)
                        self.assertEqual(result.stderr, "Gate placement blocked. no machine is left\n")
                        run.assert_called_once()

    def test_pinned_gate_keeps_only_aws_and_refuses_a_pin_that_aws_cannot_take(self) -> None:
        # List 931: a pinned run never runs on another machine.
        command = (*GATE_COMMAND, "--box-type", "c7a.8xlarge")
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            with mock.patch("scripts.aws_target.gate_pin.read_pin_refusal", return_value=None):
                with self.assertRaisesRegex(first_step.FirstStepRefused, "^gate.py --box-type c7a.8xlarge runs only on AWS: "):
                    _ = first_step.gate_targets(command, source=source)
                _ = register_scaler(fixture)
                pinned = first_step.gate_targets(command, source=source)
            self.assertEqual(pinned.names, ("claude-aws",))
            self.assertEqual(dict(pinned.exclusions)["natedev"], "gate.py --box-type c7a.8xlarge runs only on AWS")
            with (mock.patch("scripts.aws_target.gate_pin.read_pin_refusal", return_value="--box-type c7a.8xlarge is not a deployed gate type"),
                  self.assertRaisesRegex(first_step.FirstStepRefused, "not a deployed gate type")):
                _ = first_step.gate_targets(command, source=source)

    def test_copies_run_nested_named_gate_reuses_the_parent(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            script = source / "gate.py"
            _ = script.write_text("raise SystemExit(17)\n")
            command = ("python3", str(script), *MODULE_GATE_COMMAND[2:])
            parent = client.OuterReservation("parent", os.getpid())
            with (mock.patch.object(gate_targets, "outer_reservation", return_value=parent),
                  mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(source)),
                  mock.patch.object(copies, "commit_at", return_value="fixture-tip"),
                  mock.patch.object(copies, "standing", return_value=nullcontext(source)),
                  mock.patch.object(first_step, "admitted_run",
                                    side_effect=AssertionError("A nested gate requested admission."))):
                self.assertEqual(copies.main(["run", "--repo", str(source), "--commit", "HEAD", "--", *command]), 17)

    def test_nested_gate_reports_targets_to_the_parent_reservation(self) -> None:
        from scripts.production import gate

        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            command = ("python3", str(source / "gate.py"), "--tests-only", "--module", "production/test_gate.py")
            parent = client.OuterReservation("parent", os.getpid())

            def run(argv: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
                self.assertEqual(tuple(argv), command)
                report.assert_not_called()
                return subprocess.CompletedProcess(argv, gate.main(list(argv[2:])))

            with (mock.patch.object(gate_targets, "outer_reservation", return_value=parent),
                  mock.patch.object(gate, "outer_reservation", return_value=parent),
                  mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: "parent"}),
                  build_folders.use_build_root(fixture.root / "build"),
                  mock.patch.object(gate, "test_run_folder", return_value=nullcontext()),
                  mock.patch.object(gate, "run_tests_only", return_value=17),
                  mock.patch.object(copies, "run_prepared_gate", side_effect=run),
                  mock.patch.object(first_step, "report_parent_gate_targets", return_value=nullcontext()) as report):
                self.assertEqual(copies.main(["gate-step", "--repo", str(source), "--", *command]), 17)
            report.assert_called_once_with(parent)

    def test_direct_and_nightly_requests_keep_targets_across_switch_changes(self) -> None:
        scaler = SCALER_TARGET_NAME
        local = "fixture-home"
        for aws, lanes in (("on", 1), ("off", 1), ("off", 0)):
            with self.subTest(aws=aws, lanes=lanes), PlacementFixture() as fixture:
                source = gate_source(fixture, "claude_commands", enabled="off")
                _ = register_scaler(fixture)
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                    f"targets={scaler},mac-linux,{local}\nenabled.{scaler}={aws}\n"
                    + f"kind.{local}=local\nplatform.{local}=linux\nenabled.{local}=on\n"
                    + f"lanes.{local}.claude_commands={lanes}\n")
                for mode, prepared in (("--types-only", True), ("--tests-only", True), ("--tests-only", False)):
                    with self.subTest(mode=mode, prepared=prepared):
                        args = gate.GateArguments(command=(*GATE_COMMAND[:2], mode),
                                                  prepared_copy=prepared)
                        selected = gate.gate_placement_targets(args, source)
                        if prepared:
                            self.assertEqual(selected.names, (scaler, "mac-linux", local))
                            self.assertEqual(selected.exclusions, ())
                        else:
                            self.assertEqual(selected.names, ("mac-linux", local))
                            self.assertEqual(selected.exclusions, (("aws", gate.DIRECT_GATE_TARGETS_ONLY),))

    def test_nightly_waits_for_aws_with_natedev_and_mac_linux_off(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            scaler, *_ = scaler_gate_request(fixture).constraints.candidates
            registry = fixture.root / "build_targets.conf"
            _ = write_config_fixture(registry, "settings.mac-linux=mac_linux.conf\n"
                + "enabled.natedev=off\nenabled.mac-linux=off\nenabled.claude-aws=off\n")
            owner = fixture.fixture_owner(os.getpid(), "123")
            command = (*GATE_COMMAND[:2], "--types-only", "--merge-branch", "main", "--unit", "fixture")

            def wait_then_grant(request: wire.PlacementRequest, _reason: str,
                                **_options: object) -> wire.Assignment:
                self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
                self.assertEqual(request.constraints.command, command)
                self.assertEqual(tuple(item.destination.target for item in request.constraints.candidates),
                                 ("claude-aws", "mac-linux", "natedev"))

                all_off, = fixture.server.handle_request(request)
                assert isinstance(all_off, wire.PlacementWait), all_off
                self.assertEqual(all_off.position, 1)
                view, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(view, wire.ViewReply), view
                row, = view.reading.view.waiting
                reasons = memory_feed.waiting_candidate_reasons(row)
                self.assertIn("claude-aws: the target is off", reasons)
                self.assertIn("mac-linux: the guest is off", reasons)
                self.assertIn("natedev: the target is off", reasons)

                _ = write_config_fixture(registry, "enabled.claude-aws=on\n")
                fixture.clock.advance(1)
                busy = placement.TemporaryExclusion("no capacity")
                _ = publish_candidate(fixture, request, busy)
                aws_busy, = fixture.server.handle_request(request)
                assert isinstance(aws_busy, wire.PlacementWait), aws_busy
                self.assertEqual(aws_busy.position, all_off.position)
                self.assertEqual(aws_busy.since, all_off.since)
                self.assertIn(placement.CandidateEligibility(scaler.destination, busy), aws_busy.eligibility)

                fixture.clock.advance(1)
                _ = read_aws_gate_evidence(fixture, request)
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.Assignment), reply
                self.assertEqual(reply.assignment.destination, scaler.destination)
                self.assertEqual(reply.assignment.episode, request.episode)
                self.assertEqual(reply.assignment.since, all_off.since)
                return reply

            with (mock.patch.object(records, "process_start_time", return_value=owner.start_time),
                  mock.patch.object(first_step, "time", mock.Mock(time=fixture.clock.now)),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(queue_place, "wait_for_placement", side_effect=wait_then_grant) as place,
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  forbid_admission_calls()):
                targets = gate.gate_placement_targets(gate.GateArguments(command=command, prepared_copy=True), source)
                with first_step.admitted_run(command, source, targets=targets) as admitted:
                    self.assertIsInstance(admitted.grant, first_step.OwnedGatePlacement)
                place.assert_called_once()

    def test_default_gate_reports_an_unregistered_aws_target(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            selected = first_step.gate_targets(GATE_COMMAND, source)
            self.assertEqual(selected.names, ("mac-linux", "natedev"))
            self.assertEqual(selected.exclusions, (("aws", gate_targets.TARGET_NOT_CONFIGURED),))

    def test_default_gate_leaves_switch_reasons_to_the_queue(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            _ = register_scaler(fixture)
            # The request keeps every target; the queue applies AWS first at each pass (List 2521).
            enabled = first_step.gate_targets(GATE_COMMAND, source)
            self.assertEqual(enabled.names, ("claude-aws", "mac-linux", "natedev"))
            self.assertEqual(enabled.exclusions, ())
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
            # A switched-off scaler stays; the queue reads its switch at each pass (bob, Dec 9).
            disabled = first_step.gate_targets(GATE_COMMAND, source)
            self.assertEqual(disabled.names, ("claude-aws", "mac-linux", "natedev"))
            self.assertEqual(disabled.exclusions, ())

    def test_named_gate_keeps_a_switched_off_scaler_for_the_queue_to_read(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            _ = register_scaler(fixture)
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=off\n")
            targets = gate_names(("natedev", "claude-aws"))
            owner = fixture.fixture_owner(os.getpid(), "123")
            def check_request(request: wire.PlacementRequest, _reason: str, **_options: object) -> wire.Assignment:
                scaler = next(candidate for candidate in request.constraints.candidates
                              if candidate.destination.provider == "scaler")
                self.assertEqual(scaler.eligibility, placement.AllowedHost())
                raise first_step.FirstStepRefused("The fixture checked the gate request")

            with (mock.patch.object(records, "process_start_time", return_value=owner.start_time),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(queue_place, "wait_for_placement", side_effect=check_request),
                  self.assertRaisesRegex(first_step.FirstStepRefused, "The fixture checked the gate request")):
                with first_step.admitted_run(GATE_COMMAND, source, targets=targets):
                    self.fail("The gate received a placement")

    def test_first_step_submits_the_registered_scaler(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=mac-linux,natedev,claude-aws\nkind.claude-aws=scaler\n"
                + "settings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on\n")
            _ = write_config_fixture(fixture.root / "build_targets.conf", "enabled.claude-aws=on\n")
            owner = fixture.fixture_owner(os.getpid(), "123")

            def grant(request: wire.PlacementRequest, _reason: str, **_options: object) -> wire.Assignment:
                candidate, = request.constraints.candidates
                self.assertEqual(candidate.destination.target, "claude-aws")
                self.assertEqual(candidate.destination.provider, "scaler")
                self.assertEqual(candidate.settings, placement.ExplicitProviderSettings(fixture.root / "cloud_gate.conf"))
                self.assertEqual(candidate.eligibility, placement.AllowedHost())
                # The route names no machine (List 2760); the gate targets come from the configuration (L2602).
                self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
                self.assertEqual(request.identity.gate_targets, gate_names(("claude-aws",)))
                raise first_step.FirstStepRefused("The fixture checked the gate request")

            with (mock.patch.object(records, "process_start_time", return_value=owner.start_time),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(queue_place, "wait_for_placement", side_effect=grant) as place,
                  self.assertRaisesRegex(first_step.FirstStepRefused, "The fixture checked the gate request")):
                with first_step.admitted_run(GATE_COMMAND, source, targets=gate_names(("claude-aws",))):
                    self.fail("The gate received a placement")
            place.assert_called_once()

    def test_hana_gate_has_no_default_targets(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "hana")
            self.assertEqual(first_step.gate_targets(GATE_COMMAND, source=source).names, ())

    def test_disabled_targets_keep_the_claude_gate_in_the_queue(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands", enabled="off")
            _ = register_scaler(fixture)
            registry = fixture.root / "build_targets.conf"
            _ = write_config_fixture(registry, "enabled.natedev=on\nenabled.claude-aws=off\n"
                                     + "lanes.natedev.claude_commands=0\n")
            selected = first_step.gate_targets(GATE_COMMAND, source=source)
            self.assertEqual(selected.names, ("claude-aws", "mac-linux", "natedev"))
            self.assertEqual(selected.exclusions, ())
            owner = fixture.fixture_owner(os.getpid(), "123")

            def reopened_place(request: wire.PlacementRequest, _reason: str,
                               **_options: object) -> wire.LocalPlacementGranted:
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.PlacementWait), waiting
                self.assertEqual(waiting.position, 1)
                view, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(view, wire.ViewReply)
                row, = view.reading.view.waiting
                reasons = memory_feed.waiting_candidate_reasons(row)
                for target in selected.names:
                    self.assertIn(f"{target}:", reasons)

                _ = write_config_fixture(registry, "lanes.natedev.claude_commands=1\n")
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.LocalPlacementGranted), reply
                self.assertEqual(reply.assignment.destination, local_candidate(fixture).destination)
                self.assertEqual(reply.assignment.since, waiting.since)
                return reply

            with (mock.patch.object(records, "process_start_time", return_value=owner.start_time),
                  mock.patch.object(first_step, "time", mock.Mock(time=fixture.clock.now)),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(queue_place, "wait_for_placement", side_effect=reopened_place),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()),
                  forbid_admission_calls()):
                with first_step.admitted_run(GATE_COMMAND, source, targets=selected) as admitted:
                    self.assertIsInstance(admitted.grant, first_step.GatePlacement)
            _ = write_config_fixture(registry, "enabled.natedev=invalid\n")
            with self.assertRaisesRegex(first_step.FirstStepRefused, "enabled.natedev"):
                _ = first_step.gate_targets(GATE_COMMAND, source=source)

    def test_bad_target_settings_refuse_when_the_other_targets_are_off(self) -> None:
        for reason, value, with_history in (
                ("kind.claude-aws", "invalid", False),
                ("kind.claude-aws", "invalid", True),
                ("targets", "claude-aws,mac-linux,natedev,natedev", True),
                ("platform.natedev", "invalid", True),
                ("settings.claude-aws", "", True),
                ("guest settings are unreadable", None, False)):
            with self.subTest(reason=reason, with_history=with_history), PlacementFixture() as fixture:
                source = gate_source(fixture, "claude_commands", enabled="on" if value is None else "off")
                _ = register_scaler(fixture)
                registry = fixture.root / "build_targets.conf"
                _ = write_config_fixture(registry, "enabled.natedev=off\nenabled.claude-aws=off\n")
                if with_history:
                    for command in (("init", "-q"), ("add", registry.name),
                                    ("-c", "user.name=Gate Fixture", "-c", "user.email=gate@example.invalid",
                                     "commit", "-qm", "Save the valid registry")):
                        _ = subprocess.run(("git", "-C", str(fixture.root), *command), capture_output=True,
                                           check=True, timeout=TEST_HANG_GUARD_SECS)
                if value is None:
                    settings = fixture.root / "mac_linux.conf"
                    settings.unlink()
                    settings.mkdir()
                else:
                    _ = write_config_fixture(registry, f"{reason}={value}\n")
                with (self.assertRaisesRegex(first_step.FirstStepRefused, reason)):
                    _ = first_step.gate_targets(GATE_COMMAND, source)

    def test_disabling_only_mac_linux_keeps_its_candidate(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands", enabled="off")
            selected = first_step.gate_targets(GATE_COMMAND, source=source)
            self.assertEqual(selected.names, ("mac-linux", "natedev"))
            self.assertEqual(selected.exclusions, (("aws", gate_targets.TARGET_NOT_CONFIGURED),))

    def test_default_gate_omits_an_unsupported_linux_target(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            _ = write_config_fixture(fixture.root / "build_targets.conf",
                "targets=linux-extra,natedev\nkind.linux-extra=ssh\nplatform.linux-extra=linux\n"
                + "settings.linux-extra=linux-extra.conf\n")
            _ = (fixture.root / "linux-extra.conf").write_text("host=fixture-linux\nkinds=check,test\n")
            self.assertEqual(first_step.gate_targets(GATE_COMMAND, source=source).names, ("natedev",))

    def test_default_gate_omits_mac_linux_when_its_enable_key_is_missing(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            registry = fixture.root / "build_targets.conf"
            _ = registry.write_text(registry.read_text().replace("enabled.mac-linux=on\n", ""))
            self.assertEqual(first_step.gate_targets(GATE_COMMAND, source=source).names, ("natedev",))

    def test_named_module_gate_keeps_both_explicit_targets_eligible(self) -> None:
        self.check_named_gate_candidates(MODULE_GATE_COMMAND)

    def test_named_module_gate_accepts_a_guest_only_target(self) -> None:
        self.check_named_gate_candidates(MODULE_GATE_COMMAND, targets=("mac-linux",))

    def test_named_module_gate_offers_the_guest_by_default(self) -> None:
        self.check_named_gate_candidates(MODULE_GATE_COMMAND, targets=None)

    def test_named_plain_gate_keeps_both_targets_eligible(self) -> None:
        self.check_named_gate_candidates(GATE_COMMAND)

    def check_named_gate_candidates(self, command: tuple[str, ...], *,
                                    targets: placement.GateTargets | tuple[str, ...] | None = ("natedev", "mac-linux")) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            owner = fixture.fixture_owner(os.getpid(), "123")
            guest = mac_linux_candidate()
            if targets is None:
                with mock.patch.dict(os.environ, {"BUILDLOG_RESERVED_STEP": ""}):
                    targets = first_step.gate_targets(command, source=source)
                self.assertEqual(targets.names, ("mac-linux", "natedev"))
            selected = targets if isinstance(targets, placement.GateTargets) else gate_names(targets)
            names = selected.names
            candidates = (guest, local_candidate(fixture)) if "natedev" in names else (guest,)

            def grant(request: wire.PlacementRequest) -> wire.LocalPlacementGranted | wire.Assignment:
                _ = publish_candidate(fixture, request)
                reply, = fixture.connect(request).replies()
                assert isinstance(reply, (wire.Assignment, wire.LocalPlacementGranted)), reply
                return reply

            with (mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "target-state")}),
                  mock.patch.object(records, "process_start_time", return_value=owner.start_time),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(client, "acquire_placement", side_effect=grant) as acquire,
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok())):
                with first_step.admitted_run(command, source, targets=selected) as admitted:
                    placed = admitted.grant
                    assert isinstance(placed, first_step.OwnedGatePlacement)
                    self.assertEqual(placed.grant.assignment.destination.target, "mac-linux")
                    self.assertEqual(placed.request.constraints.candidates, candidates)
                    acquire.assert_called_once_with(placed.request)

    def test_local_gate_keeps_its_reservation_and_assignment_through_the_handoff(self) -> None:
        position = CopyQueuePosition("episode", 3)
        assignment = placement.PlacementAssignment(position.episode, "attempt",
            placement.PlacementDestination("local", "natedev", "fixture-host", claim_state.WHOLE_MAC),
            execution_identity.SourceKeyKnown("source"), placement.SubmittingOwner("fixture-host", 1, "2"),
            NoOwningSession(), position.since)
        profile = records.ProgramProfile("gate", "/fixture", "/fixture",
            records.HistoryPeakSizing(1, records.FirstProgramPeak(1), 0.0))
        request = wire.PlacementRequest(position.episode, assignment.owner, position.since, profile,
            placement.PlacementConstraints(assignment.source_key, ("gate.py",), "/fixture", "", assignment.session,
                (placement.PlacementCandidate(assignment.destination),)))
        grant = first_step.OwnedGatePlacement(wire.LocalPlacementGranted(assignment, PROGRAM_GRANT), request)
        admitted = first_step.FirstStepAdmission(position, grant, Path("/fixture/assignment.json"))

        with (mock.patch.dict(os.environ),
              mock.patch.object(queue_place, "release_place", return_value=wire.Ok()) as release,
              mock.patch.object(client, "cancel_placement", return_value=wire.Ok()) as cancel):
            admitted.handoff(Path("/fixture"))
            # The gate keeps the reservation through the suites.
            release.assert_not_called()
            cancel.assert_not_called()
            self.assertEqual(os.environ["BUILDLOG_PLACEMENT_FILE"], str(admitted.assignment_file))
            self.assertEqual(os.environ["BUILDLOG_PLACEMENT_EPISODE"], assignment.episode)
            self.assertEqual(admitted.grant, grant)
            admitted.close()
            cancel.assert_called_once()
            self.assertIsInstance(admitted.grant, first_step.HandedOff)

    def test_one_failed_key_read_is_no_changed_source_and_a_refusal_gives_the_reason(self) -> None:
        def assignment(source_key: execution_identity.SourceIdentity) -> placement.PlacementAssignment:
            return placement.PlacementAssignment("episode", "attempt",
                placement.PlacementDestination("local", "natedev", "fixture-host", claim_state.WHOLE_MAC),
                source_key, placement.SubmittingOwner("fixture-host", 1, "2"), NoOwningSession(), 0)

        placed = assignment(execution_identity.SourceKeyKnown("placed"))
        slow = treekey.KeyUnread("git status did not end in 10 s")
        corrupt = treekey.KeyUnread("git status exited 128: fatal: index file corrupt")
        changed = "The requested source does not match the placement source: placement key placed, checkout key changed"
        for reads, expected in ((["placed"], None),
                                (["changed"], changed),
                                ([slow, "placed"], None),
                                ([slow, "changed"], changed),
                                ([slow, corrupt], "The source tree key cannot be read: first read: git status did not end in 10 s; "
                                                  + "second read: git status exited 128: fatal: index file corrupt")):
            with self.subTest(reads=reads), mock.patch.object(treekey, "read_tree_key", side_effect=reads) as read:
                self.assertEqual(first_step.source_refusal(placed, Path("/fixture")), expected)
                self.assertEqual(read.call_count, len(reads))
        with mock.patch.object(treekey, "read_tree_key", return_value="placed"):
            self.assertEqual(first_step.source_refusal(
                assignment(execution_identity.SourceKeyUnavailable("git failed")), Path("/fixture")),
                "The requested source does not match the placement source: "
                + "placement key unavailable (git failed), checkout key placed")

    def test_a_gate_with_an_unread_source_key_refuses_with_the_reason_before_placement(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            unread = treekey.KeyUnread("git status exited 128: fatal: index file corrupt")
            with (mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: ""}),
                  mock.patch.object(treekey, "read_tree_key", return_value=unread),
                  mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(client, "acquire_placement") as acquire,
                  forbid_admission_calls(),
                  self.assertRaisesRegex(first_step.FirstStepRefused,
                      "^The source tree key cannot be read: first read: git status exited 128: fatal: index file corrupt; "
                      + "second read: git status exited 128: fatal: index file corrupt$")):
                with first_step.admitted_run(GATE_COMMAND, source, targets=gate_names(("natedev",))):
                    self.fail("a gate with no source key was placed")
            acquire.assert_not_called()

    def test_named_gate_places_one_request_and_exports_the_assignment(self) -> None:
        clock = FakeClock()
        git = treekey.git

        def slow_status(directory: str, *args: str, environment: Mapping[str, str] | None = None,
                        stdin: int = subprocess.DEVNULL) -> subprocess.Popen[bytes]:
            process = git(directory, *args, environment=environment, stdin=stdin)
            if args[0] == "status":
                communicate = process.communicate

                def finish(data: bytes | None, *, timeout: float) -> tuple[bytes, bytes]:
                    clock.advance(12)
                    if timeout < 12:
                        raise subprocess.TimeoutExpired(process.args, timeout)
                    return communicate(data, timeout=timeout - 12)

                _ = self.enterContext(mock.patch.object(process, "communicate", finish))
            return process

        with mock.patch.object(treekey, "time", clock), mock.patch.object(treekey, "git", slow_status):
            self.check_gate_placement((*GATE_COMMAND[:2], "--affected"),
                                      ("test-affected", "test-affected", "test affected"), use_default=False)
        self.assertGreater(clock.monotonic(), 11)

    def test_default_claude_gate_places_one_request_and_exports_the_assignment(self) -> None:
        self.check_gate_placement(GATE_COMMAND, ("gate", "test-all", "test all"), use_default=True)

    def check_gate_placement(self, command: tuple[str, ...], expected_identity: tuple[str, str, str], *,
                             use_default: bool) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "claude_commands")
            configured = conf.read("build_targets").text("targets").split(",")
            expected = tuple(name for name in configured if name != "mac")
            with mock.patch.dict(os.environ, {client.RESERVED_STEP_ENV: ""}):
                if use_default:
                    targets = first_step.gate_targets(command, source=source)
                    self.assertEqual(targets.names, expected)
                    nightly = (*GATE_COMMAND[:2], "--types-only", "--merge-branch", "main", "--unit", "fixture")
                    self.assertEqual(first_step.gate_targets(nightly, source=source).names, expected)
                    modules = (*GATE_COMMAND, "--module=fixture/test_gate.py")
                    promote = (*GATE_COMMAND[:2], "--promote-only", "--merge-branch", "main")
                    self.assertEqual(first_step.gate_targets(modules, source=source).names, expected)
                    self.assertEqual(first_step.gate_targets(promote, source=source).names, ())
                    _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=natedev,mac\n")
                    self.assertEqual(first_step.gate_targets(GATE_COMMAND, source=source).names, ("natedev",))
                    _ = write_config_fixture(fixture.root / "build_targets.conf", "targets=" + ",".join(configured) + "\n")
                else:
                    targets = gate_names(expected[::-1])
            remote = mac_linux_candidate()
            local = local_candidate(fixture)
            requests: list[wire.PlacementRequest] = []

            def grant(request: wire.PlacementRequest) -> wire.Assignment:
                requests.append(request)
                return wire.Assignment(placement.PlacementAssignment(request.episode, "attempt", remote.destination,
                    request.constraints.source_key, request.owner, request.constraints.session, request.since))

            with (mock.patch.dict(os.environ,
                      {"BUILDLOG_FIRST_STEP_ASSIGNMENT": "outer-file", "BUILDLOG_PLACEMENT_EPISODE": "outer-episode",
                       "BUILDLOG_PLACEMENT_SIDECAR": "outer-sidecar"}),
                  mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(client, "acquire_placement", side_effect=grant),
                  mock.patch.object(queue_place, "request_place", return_value=PROGRAM_GRANT) as program,
                  mock.patch.object(queue_place, "release_place", return_value=wire.Ok()),
                  mock.patch.object(client, "cancel_placement", return_value=wire.Ok()) as cancel,
                  forbid_admission_calls()):
                _ = os.environ.pop("BUILDLOG_PLACEMENT_FILE", None)
                with first_step.admitted_run(command, source, targets=targets) as admitted:
                    self.assertEqual(len(requests), 1)
                    request = requests[0]
                    self.assertEqual(request.constraints.candidates, (remote, local))
                    self.assertEqual(request.constraints.command, command)
                    self.assertEqual(request.run, wire.RunIdentity(os.getpid(), "123"))
                    job = request.identity.job
                    self.assertEqual(job, command_job(command))
                    assert isinstance(job, StepJob)
                    self.assertEqual((request.identity.step, job.step, request.identity.what), expected_identity)
                    self.assertIsInstance(request.profile, records.ProgramProfile)
                    assert isinstance(request.local, wire.LocalAdmissionContext)
                    self.assertEqual(request.local.argv, (expected_identity[0],))
                    self.assertEqual(request.local.sidecar, str(fixture.root / "placement.cgroup"))
                    self.assertNotIn("BUILDLOG_PLACEMENT_SIDECAR", os.environ)

                    saved = client.read_assignment(admitted.assignment_file).assignment
                    self.assertEqual(saved.owner, request.owner)
                    self.assertEqual(saved.destination, remote.destination)
                    admitted.handoff(fixture.root)
                    self.assertEqual(os.environ["BUILDLOG_PLACEMENT_FILE"], str(admitted.assignment_file))
                    self.assertEqual(os.environ["BUILDLOG_PLACEMENT_EPISODE"], saved.episode)
                    self.assertEqual(os.environ["BUILDLOG_PLACEMENT_SIDECAR"], request.local.sidecar)
                    self.assertNotIn("BUILDLOG_FIRST_STEP_ASSIGNMENT", os.environ)
                    cancel.assert_not_called()
                self.assertNotIn("BUILDLOG_PLACEMENT_FILE", os.environ)
                self.assertEqual(os.environ["BUILDLOG_PLACEMENT_EPISODE"], "outer-episode")
                self.assertEqual(os.environ["BUILDLOG_PLACEMENT_SIDECAR"], "outer-sidecar")
                self.assertEqual(os.environ["BUILDLOG_FIRST_STEP_ASSIGNMENT"], "outer-file")
                cancel.assert_called_once()
                program.assert_not_called()

    def test_unnamed_gate_uses_program_memory_admission(self) -> None:
        with PlacementFixture() as fixture:
            source = gate_source(fixture, "hana")
            with (mock.patch.object(records, "process_start_time", return_value="123"),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(fixture.root)),
                  mock.patch.object(first_step, "_placement_grant") as place,
                  mock.patch.object(queue_place, "request_place", return_value=PROGRAM_GRANT) as program,
                  mock.patch.object(queue_place, "release_place", return_value=wire.Ok()) as release,
                  forbid_admission_calls()):
                with first_step.admitted_run(GATE_COMMAND, source) as admitted:
                    refresh = cast(object, program.call_args.args[0])
                    assert isinstance(refresh, queue_place.RefreshedRequest)
                    request = refresh.refresh()
                    profile = request.profile
                    assert isinstance(profile, records.ProgramProfile)
                    self.assertEqual(profile.program, "gate")
                    self.assertGreater(profile.sizing.first_peak_bytes, 0)
                    self.assertEqual(request.argv, ("gate",))
                    self.assertEqual(request.identity.what, "test all")
                    admitted.handoff(source)
                    self.assertNotIn("BUILDLOG_PLACEMENT_FILE", os.environ)
                    self.assertNotIn("BUILDLOG_PLACEMENT_SIDECAR", os.environ)
                    self.assertFalse(admitted.assignment_file.exists())
                program.assert_called_once()
                release.assert_called_once_with(PROGRAM_GRANT.reservation, 0, PROGRAM_GRANT.cleanup_timing, "handed_off")
                place.assert_not_called()

    def test_close_after_verify_cancels_the_completed_remote_placement(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            claim = adopt_assignment(fixture, request, assignment)
            grant = wire.Assignment(assignment)
            path = fixture.root / "assignment.json"
            client.write_assignment(path, grant)
            admitted = first_step.FirstStepAdmission(CopyQueuePosition(request.episode, request.since), grant, path)

            admitted.handoff(fixture.root)
            self.assertEqual(os.environ["BUILDLOG_FIRST_STEP_ASSIGNMENT"], str(path))
            self.assertIsInstance(fixture.connect(consume_permission("launch", assignment, claim)).replies()[-1],
                                  wire.FirstAuthorization)
            _ = publish_candidate(fixture, request)
            completed, = fixture.connect(wire.ExecutionReport("done", assignment, claim,
                execution_identity.ExecutionNotStarted(), placement.AttemptCompleted(0), placement.DispatchPathSettled())).replies()
            assert isinstance(completed, wire.DispatchStatus)
            self.assertEqual(completed.state, placement.ClosedAssignment("completed"))

            with fixture.serving():
                self.assertEqual(client.cancel_placement(wire.CancelPlacement(
                    "verify-exit", request.episode, request.owner, "verify ended")), wire.Ok())
                with fixture.loop_turn():
                    self.assertNotIn(request.episode, fixture.server.placement_requests)
                admitted.close()
                with self.assertRaises(wire.AdmissionUnavailable) as refusal:
                    _ = client.cancel_placement(wire.CancelPlacement(
                        "after-close", request.episode, request.owner, "verify ended"))
                self.assertEqual(refusal.exception.reason, wire.PLACEMENT_REQUEST_MISSING_REASON)
            self.assertIsInstance(admitted.grant, first_step.HandedOff)

    def test_a_held_verify_step_hands_its_route_and_cancels_only_an_unadopted_grant(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            destination = register_scaler(fixture).destination
            assignment = placement.PlacementAssignment(request.episode, "attempt", destination,
                request.constraints.source_key, request.owner, request.constraints.session, request.since)
            for adopted in (False, True):
                with self.subTest(adopted=adopted):
                    held = first_step.HeldVerifyStep(request, CopyQueuePosition(request.episode, 5.0),
                                                     fixture.root / "assignment.json")
                    with mock.patch.object(queue_place, "wait_for_placement", return_value=wire.Assignment(assignment)):
                        held.wait(lambda: False)
                    environment = held.handoff()
                    self.assertEqual(environment["BUILDLOG_RUN"], f"{request.owner.pid}:{request.owner.start_time}")
                    self.assertEqual(environment["BUILDLOG_FIRST_STEP_ASSIGNMENT"], str(held.assignment_file))
                    self.assertEqual(environment["BUILDLOG_FIRST_STEP_SINCE"], "5.0")
                    self.assertEqual(environment["BUILDLOG_FIRST_STEP_ROUTE"].split("\t")[-2:], [request.episode, "attempt"])
                    if adopted:
                        held.adopted()
                    with mock.patch.object(client, "cancel_placement") as cancel:
                        held.close()
                    self.assertEqual(cancel.call_count, 0 if adopted else 1)

    def test_held_local_steps_of_one_owner_take_no_more_folders_than_steps_that_run_at_once(self) -> None:
        # List 2714: a search run takes its numbered folder at the grant of its held first step. The verify step
        # adopts the handed environment; without one it asks the queue again with a new time. The verify step of
        # run 1 dies before its finish, so only the holder can end its grant.
        with PlacementFixture() as fixture:
            fixture.free(12 * GIB)
            write_pressure_reading(fixture.root / "pressure")
            local = local_candidate(fixture)
            base = placement_request(fixture)

            def local_request(episode: str, since: float, owner: placement.SubmittingOwner) -> wire.PlacementRequest:
                return replace(base, episode=episode, owner=owner, since=since,
                               prerequisite=placement.TokenNotRequired(),
                               constraints=replace(base.constraints, candidates=(local,)))

            def service(request: wire.Request, *arguments: object, **options: object) -> wire.Reply:
                del arguments, options
                reply, = fixture.server.handle_request(request)
                return reply

            held = {local_request(f"held-{run}", base.since + run, base.owner): run for run in range(4)}
            for request in held:
                _ = fixture.server.handle_request(request)
            # One owner and one source: the four requests wait side by side.
            self.assertEqual({request.episode for request in held} - set(fixture.server.placement_requests), set())
            waiting = dict(held)
            runs: dict[str, int] = {}
            running: list[wire.LocalPlacementGranted] = []
            holders: dict[str, first_step.HeldVerifyStep] = {}
            folders: set[int] = set()
            highest = 0
            with (mock.patch.object(client, "_query", side_effect=service),
                  mock.patch.object(client, "_mutation", side_effect=service)):
                for _ in range(20):
                    for request in sorted(waiting, key=lambda request: request.since):
                        fixture.allow_next_start()
                        reply, = fixture.server.handle_request(request)
                        if not isinstance(reply, wire.LocalPlacementGranted):
                            continue
                        run = waiting.pop(request)
                        runs[request.episode] = run
                        if request not in held:
                            running.append(reply)
                            continue
                        folders.add(run)
                        highest = max(highest, len(folders))
                        step = first_step.HeldVerifyStep(request, CopyQueuePosition(request.episode, request.since),
                                                         fixture.root / f"held-{run}.json")
                        step.state = first_step.StepGranted(reply)
                        client.write_assignment(step.assignment_file, reply)
                        if step.handoff().get("BUILDLOG_FIRST_STEP_ASSIGNMENT"):
                            step.adopted()
                            holders[request.episode] = step
                            running.append(reply)
                        else:
                            verify = fixture.proc.spawn()
                            waiting[local_request(f"step-{run}", fixture.clock.now(), placement.SubmittingOwner(
                                fixture.server.host, verify.pid, verify.start_time))] = run
                    for reply in running:
                        run = runs[reply.assignment.episode]
                        if run != 1:
                            _ = client.finish_local(reply, 0)
                        if (holder := holders.get(reply.assignment.episode)) is not None:
                            holder.returned()
                            self.assertEqual(holder.state, first_step.StepHanded())
                        folders.discard(run)
                    running.clear()
                    if not waiting:
                        break
            self.assertEqual(([request.episode for request in waiting], folders, highest), ([], set(), 1))
            self.assertEqual(sorted(holders), [f"held-{run}" for run in range(4)])
            self.assertEqual(fixture.server.reservations, {})

    def test_an_adopted_local_grant_waits_for_close_when_the_service_does_not_answer(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            local = local_candidate(fixture)
            assignment = placement.PlacementAssignment(request.episode, "attempt", local.destination,
                request.constraints.source_key, request.owner, request.constraints.session, request.since)
            grant = wire.LocalPlacementGranted(assignment, PROGRAM_GRANT)
            held = first_step.HeldVerifyStep(request, CopyQueuePosition(request.episode, 5.0),
                                             fixture.root / "assignment.json", first_step.StepGranted(grant))
            held.adopted()
            down = wire.AdmissionUnavailable("connect refused")
            with (mock.patch.object(client, "placement_status", side_effect=down) as status,
                  mock.patch.object(client, "finish_local") as finish):
                held.returned()
                self.assertEqual(held.state, first_step.StepAdopted(grant))
                with self.assertRaises(wire.AdmissionUnavailable):
                    held.close()
            self.assertEqual((status.call_count, finish.call_count, held.state), (2, 0, first_step.StepHanded()))

    def test_a_held_verify_step_that_leaves_the_queue_is_refused(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            held = first_step.HeldVerifyStep(request, CopyQueuePosition(request.episode, 5.0),
                                             fixture.root / "assignment.json")
            with (mock.patch.object(queue_place, "wait_for_placement", return_value=client.LeftQueue()) as wait,
                  self.assertRaises(first_step.FirstStepRefused)):
                held.wait(lambda: True)
            self.assertTrue(cast(Callable[[], bool], wait.call_args.kwargs["leave"])())
            self.assertEqual(held.state, first_step.StepWaiting())

    def test_close_propagates_a_coordinator_mismatch(self) -> None:
        with PlacementFixture() as fixture:
            request = placement_request(fixture)
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            other_owner = replace(assignment.owner, start_time=assignment.owner.start_time + "0")
            grant = wire.Assignment(replace(assignment, owner=other_owner))
            admitted = first_step.FirstStepAdmission(CopyQueuePosition(request.episode, request.since),
                                                     grant, fixture.root / "assignment.json")

            with fixture.serving(), self.assertRaisesRegex(wire.AdmissionUnavailable,
                                                          "^placement coordinator does not match$"):
                admitted.close()
            self.assertEqual(admitted.grant, grant)
