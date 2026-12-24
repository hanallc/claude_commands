"""Check the evidence for an assigned Hana GPU result."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from scripts.aws_target import config as aws_config
from scripts.aws_target import gpu_size_trial, hana_placement_adapter as adapter, ledger, test_hana_placement
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.gate_pin import Pinned, gate_pin
from scripts.aws_target.hana_placement import HanaStepRefused
from scripts.build_queue import admission_client, admission_protocol as wire, admission_records as records, execution_identity, placement
from scripts.build_queue.placement_test_support import PlacementFixture, coordinator_holder, placement_request
from scripts.build_targets import target_config
from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.buildlog import treekey
from scripts.copies import copies
from scripts.lib import conf, process_start
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state


class HanaPlacementAdapterTests(unittest.TestCase):
    def fixture(self, runs_per_region: int = 1) -> test_hana_placement.HanaGpuPlacementTests:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = write_config_fixture(fixture.root / 'build_targets.conf', 'lanes.hana-gpu.hana=2\n')
        with fixture.gpu_settings.open('a') as config:
            _ = config.write(f'# whole: 1..\nhana_gpu_runs_per_region={runs_per_region}\n')
        return fixture

    def test_cpu_caps_ignore_removed_types_and_reject_listed_gpus(self) -> None:
        fixture = self.fixture()
        path = fixture.root / 'caps.conf'
        for size in ('c7a.4xlarge', 'g6.2xlarge'):
            with self.subTest(size=size):
                _ = path.write_text('machines=m7a.4xlarge cpu 16\ntest_machines=g6.2xlarge gpu 8 off\n'
                                    + 'hana_cpu_spot_max_usd_per_hour={"m7a.4xlarge":0.25,"' + size + '":0.3}\n')
                if size == 'g6.2xlarge':
                    with self.assertRaisesRegex(ValueError, 'Unsupported Hana standard'):
                        _ = adapter.hana_cpu_spot_caps(conf.read(path))
                else:
                    self.assertEqual(adapter.hana_cpu_spot_caps(conf.read(path)), {'m7a.4xlarge': Decimal('0.25')})

    def test_type_caps_limit_each_lane_and_an_empty_map_permits_no_type(self) -> None:
        fixture = self.fixture()
        _ = write_config_fixture(fixture.root / 'build_targets.conf',
                                 'cap.hana-gpu.hana=0.50\ncap.hana-gpu.hana.gpu_tests=0.50\n')
        path = fixture.root / 'caps.conf'
        lists = ('machines=m7a.4xlarge cpu 16, c7a.4xlarge cpu 16 off\n'
                 + 'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n')
        lane = Decimal('0.50')
        cpu, gpu = 'hana_cpu_spot_max_usd_per_hour', 'hana_gpu_spot_max_usd_per_hour'
        all_gpu = {'g4dn.2xlarge': lane, 'g6.2xlarge': lane}
        for label, gpu_tests, setting, expected, outside in (
            ('lower type cap', False, cpu + '={"m7a.4xlarge":0.25}', {'m7a.4xlarge': Decimal('0.25')}, {'c7a.4xlarge'}),
            ('equal caps', True, gpu + '={"g4dn.2xlarge":0.50,"g6.2xlarge":0.50}', all_gpu, set[str]()),
            ('type outside the map', True, gpu + '={"g6.2xlarge":0.25}', {'g6.2xlarge': Decimal('0.25')}, {'g4dn.2xlarge'}),
            ('no CPU type left', False, cpu + '={"c7a.2xlarge":0.25}', {}, {'m7a.4xlarge', 'c7a.4xlarge'}),
            ('no GPU type left', True, gpu + '={"g5.2xlarge":0.25}', {}, {'g4dn.2xlarge', 'g6.2xlarge'}),
            ('absent CPU map', False, '', {'m7a.4xlarge': lane}, set[str]()),
            ('absent GPU map', True, '', all_gpu, set[str]()),
        ):
            with self.subTest(label):
                _ = path.write_text(f'{lists}{setting}\n')
                settings = conf.read(path)
                self.assertEqual(adapter.hana_spot_prices(settings, gpu_tests=gpu_tests), expected)
                self.assertEqual(adapter.hana_lane_caps(settings, gpu_tests=gpu_tests), adapter.HanaLaneCaps(lane, expected))
                self.assertEqual(adapter.hana_types_outside_map(settings), outside)
                if not expected:
                    # The deployment grants each listed type, so only the empty map can refuse this step.
                    state = target_config.ssh_target_state_directory('aws')
                    state.mkdir(parents=True, exist_ok=True)
                    _ = (state / 'gate-deployment.json').write_text(json.dumps({
                        'instance_types': ['m7a.4xlarge', 'c7a.4xlarge'],
                        'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge'],
                    }))
                    self.assertEqual(adapter.gpu_setup(HanaGpuNextestTransport(path, 'hana-gpu'), standard_spot=not gpu_tests),
                                     HanaStepRefused(adapter.GPU_SETUP_REQUIRED))

    def test_a_gpu_destination_is_never_a_guest_destination(self) -> None:
        gpu = placement.PlacementDestination('ssh', 'hana-gpu', 'hana-gpu', claim_state.RepositoryScope('hana', 'https://github.com/team/hana'), slot=1)
        guest = replace(gpu, target='fixture-guest', scope=claim_state.RepositoryScope('claude'))
        for number in (0, 1):
            with self.subTest(number=number):
                self.assertFalse(placement.is_saved_gate_guest_destination(replace(gpu, slot=number)))
                self.assertTrue(placement.is_gate_guest_destination(replace(guest, slot=number)))

    def test_queue_keeps_the_spot_reason_until_the_claim_is_released(self) -> None:
        fixture = self.fixture()
        reason = 'Spot reclaimed: Spot capacity was reclaimed'
        status, _, _, report = fixture.run_fake_gpu(reason, confirm_cleanup=False)
        self.assertEqual(status, 125)
        self.assertEqual(report.path, placement.DispatchPathPending(reason))

        with PlacementFixture() as queue:
            request = placement_request(queue)
            assignment = replace(report.assignment, episode=request.episode, owner=request.owner, since=request.since)
            claim = placement.assigned_claim_reference(assignment)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            saved = records.SavedPlacementAssignment(assignment, placement.CurrentAssignment(),
                placement.PermissionConsumed(queue.clock.now()), claim, coordinator_holder(assignment))
            queue.server.placement_requests[request.episode] = request
            queue.server.assignments[key] = saved
            queue.server.current_assignments[request.episode] = key
            with mock.patch.object(queue.server, '_start_pending', return_value=True) as pending:
                _ = queue.server.handle_request(replace(report, assignment=assignment, claim=claim))
                stored = queue.server.assignments[key].terminal_report
                assert isinstance(stored, placement.TerminalAttemptReport), stored
                self.assertEqual(stored.outcome, placement.AttemptDeclined(reason))
                self.assertEqual(stored.path, placement.DispatchPathPending(reason))

                queue.proc.kill(wire.Owner(request.owner.pid, request.owner.start_time))
                _ = queue.run_pass()
                self.assertEqual(queue.server.assignments[key].state, placement.CurrentAssignment())
                pending.return_value = False
                _ = queue.run_pass()

            ended = queue.server.assignments[key]
            self.assertEqual(ended.state, placement.ClosedAssignment(reason))
            self.assertEqual(ended.retry, placement.DoNotRetry(reason))

    def test_reclaimed_gpu_releases_the_claim_after_cleanup(self) -> None:
        fixture = self.fixture()
        reason = 'Spot reclaimed: Spot capacity was reclaimed'

        status, _, errors, report = fixture.run_fake_gpu(reason)

        self.assertEqual(status, 125)
        self.assertIn(reason, errors)
        self.assertEqual(report.outcome, placement.AttemptDeclined(reason))
        self.assertEqual(report.path, placement.DispatchPathSettled())
        self.assertEqual(placement.retry_decision(fixture.assignment.destination, reason, 0, 60),
                         placement.DoNotRetry(reason))

    def test_gpu_completion_reports_machine_end_only_after_confirmation(self) -> None:
        fixture = self.fixture()
        for confirmed, message in (
            (True, 'The GPU box has terminated'),
            (False, 'The GPU command ended; the end of the machine is not yet confirmed'),
        ):
            with self.subTest(confirmed=confirmed):
                fixture.assignment = replace(fixture.assignment, attempt=f'end-{confirmed}')
                status, _, _, report = fixture.run_fake_gpu(100, confirm_cleanup=confirmed)
                self.assertEqual(status, 100)
                self.assertEqual(report.outcome, placement.AttemptCompleted(100))
                assert isinstance(report.evidence, execution_identity.ExecutionEvidenceUnavailable)
                self.assertEqual(report.evidence.reason, message)

    def test_gpu_controller_receives_the_authorized_sidecar(self) -> None:
        fixture = self.fixture()
        sidecar = fixture.root / 'assigned step.json'
        received: list[tuple[Path, tuple[str, ...], Path | gpu_size_trial.NoGpuProgressSidecar]] = []

        def run(repo: Path, commit: str, request: gpu_size_trial.HanaGpuRequest, *,
                launch: gpu_size_trial.AssignedHanaGpuLaunch) -> gpu_size_trial.HanaGpuNextestResult:
            launch.before_service()
            received.append((repo, request.arguments, launch.sidecar))
            return gpu_size_trial.HanaGpuNextestResult('cloud-attempt', commit, 'tree', 0, '', '')

        def report(request: wire.ExecutionReport) -> wire.DispatchStatus:
            return wire.DispatchStatus(request.assignment, placement.ClosedAssignment('completed'),
                                       placement.PermissionConsumed(0))

        for label, wire_sidecar, expected in (
            ('path', str(sidecar), sidecar),
            ('absent', '', gpu_size_trial.NO_GPU_PROGRESS_SIDECAR),
        ):
            with self.subTest(sidecar=label):
                assignment = replace(fixture.assignment, attempt=label)
                received.clear()

                def authorize(request: wire.ConsumePermission) -> wire.FirstAuthorization:
                    return wire.FirstAuthorization(request.assignment, request.claim, wire_sidecar)

                with (mock.patch.object(treekey, 'tree_key', return_value='source'),
                      mock.patch.object(copies, 'capture_source', return_value='captured'),
                      mock.patch.object(admission_client, 'consume_permission', new=authorize),
                      mock.patch.object(admission_client, 'report_execution', new=report),
                      mock.patch.object(gpu_size_trial, 'run_nextest', new=run),
                      redirect_stdout(StringIO()), redirect_stderr(StringIO()) as stderr):
                    status = adapter.run_gpu_assignment(assignment, fixture.root, fixture.package, fixture.command,
                                                        fixture.root / 'gpu-result')

                self.assertEqual(status, 0, stderr.getvalue())
                self.assertEqual(received, [(fixture.root, fixture.command[3:], expected)])

    def test_claims_in_two_regions_keep_their_own_release(self) -> None:
        fixture = self.fixture()
        first = fixture.assignment
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=gate_pin('', 'us-east-1'))
        self.assertEqual(status, 0)
        fixture.assignment = replace(first, episode='second')
        status, _, _, _ = fixture.run_fake_gpu(0, pin=gate_pin('', 'us-east-2'))
        self.assertEqual(status, 0)
        remaining, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        self.assertEqual(remaining.record['claim_id'], placement.assigned_claim_reference(first).claim_id)
        self.assertEqual(remaining.record.get('gpu_region'), 'us-east-1')
        self.assertEqual(remaining.record.get('gpu_region_pin'), 'us-east-1')

    def gpu_evidence(self, fixture: test_hana_placement.HanaGpuPlacementTests,
                     selection: placement.HostSelection | None = None, *,
                     kind: placement.CommandKind = 'test', command: tuple[str, ...] = ()
                     ) -> placement.HanaGpuHostEvidence:
        assignment = fixture.assignment
        selection = placement.PinnedHost('hana-gpu') if selection is None else selection
        command = command or fixture.command
        constraints = placement.PlacementConstraints(assignment.source_key, command, str(fixture.root),
            fixture.package, assignment.session, (placement.PlacementCandidate(assignment.destination),),
            selection, command_kind=kind)
        profile = records.StepProfile('hana', 'nextest', 'fixture', records.ExpectedPeak(1024, 'fallback', 0))
        request = wire.PlacementRequest(assignment.episode, assignment.owner, assignment.since, profile, constraints)
        key = placement.HostEvidenceKey(assignment.destination, assignment.session, command, 'fixture',
            str(fixture.root), fixture.package, command_kind=kind)
        target = target_config.configured_ssh_target('hana-gpu')
        transport = adapter.read_execution_transport(target)
        assert isinstance(transport, HanaGpuNextestTransport), transport
        evidence = adapter.read_gpu_evidence(transport, key, request)
        assert isinstance(evidence, placement.HanaGpuHostEvidence), evidence
        return evidence

    def test_a_routed_hana_step_reads_the_box_as_the_pinned_run_does(self) -> None:
        """List 132: a run with no pin can use the box for a check; lint steps, tests and other kinds stay off it."""
        fixture = self.fixture()
        check = ('cargo', 'check', '--workspace')
        test = ('cargo', 'nextest', 'run', '--workspace')
        pinned = self.gpu_evidence(fixture, kind='check', command=check).eligibility
        self.assertEqual(pinned, placement.AllowedHost())
        routed = placement.ConfiguredOrder()
        self.assertEqual(self.gpu_evidence(fixture, routed, kind='check', command=check).eligibility, pinned)
        mend = ('env', 'RUSTC_WRAPPER=', 'cargo', 'mend', '--all-targets')
        cases: tuple[tuple[placement.CommandKind, tuple[str, ...], str], ...] = (
            ('test', test, adapter.GPU_PIN_REQUIRED),
            ('lint', mend, adapter.GPU_PIN_REQUIRED), ('doc', ('cargo', 'doc', '--workspace'), adapter.GPU_PIN_REQUIRED))
        for kind, command, reason in cases:
            with self.subTest(kind=kind):
                self.assertEqual(self.gpu_evidence(fixture, routed, kind=kind, command=command).eligibility,
                                 placement.FixedExclusion(reason))
                self.assertNotEqual(self.gpu_evidence(fixture, kind=kind, command=command).eligibility,
                                    placement.FixedExclusion(reason), 'a pinned run keeps its own reading')

    def test_an_unpinned_claim_reports_its_region_after_selection(self) -> None:
        fixture = self.fixture()
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False)
        self.assertEqual(status, 0)
        held, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        self.assertEqual(held.record.get('gpu_region_pin'), '')
        self.assertEqual(self.gpu_evidence(fixture).claim_regions, ())
        _ = held.path.write_text(json.dumps({**held.record, 'gpu_region': 'eu-north-1'}))
        evidence = self.gpu_evidence(fixture)
        retained, = evidence.cleanup_claims
        self.assertEqual(retained.reference.claim_id, held.record['claim_id'])
        self.assertEqual(evidence.claim_regions, ((retained.reference.claim_id, Pinned('eu-north-1')),))

    def test_dead_legacy_claim_without_a_booking_stops_blocking_other_regions(self) -> None:
        fixture = self.fixture()
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False)
        self.assertEqual(status, 0)
        held, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        _ = held.path.write_text(json.dumps({key: value for key, value in held.record.items()
                                            if key not in ('gpu_region', 'gpu_region_pin')}))
        book = ledger.CostLedger(fixture.account_dir)
        book.record_inventory(ledger.ResourceInventory(int(datetime.now(UTC).timestamp()), (), 'fixture', builder_removed=True))
        controller = fixture.account_dir / 'gpu-size-trial'
        with mock.patch.object(aws_config, 'gpu_trial_root', return_value=fixture.trials):
            self.assertEqual(self.gpu_evidence(fixture).eligibility, placement.TemporaryExclusion('busy'))
            with mock.patch.object(process_start, 'process_start', return_value=process_start.Gone()):
                with (control_lock(controller),
                      mock.patch('subprocess.run', return_value=subprocess.CompletedProcess(['systemctl'], 0)) as stop):
                    self.assertEqual(self.gpu_evidence(fixture).eligibility, placement.TemporaryExclusion('busy'))
                    self.assertEqual(stop.call_args.args[0], ['systemctl', '--user', '--no-block', 'stop',
                                     gpu_size_trial.gpu_service_name(held.record['claim_id']) + '.service'])
                (controller / 'controller.lock').unlink()
                evidence = self.gpu_evidence(fixture)
        self.assertEqual(evidence.eligibility, placement.AllowedHost())
        self.assertEqual(evidence.cleanup_claims, ())
        self.assertFalse(held.path.exists())

    def test_a_busy_region_refuses_a_pinned_run(self) -> None:
        fixture = self.fixture()
        pin = gate_pin('', 'us-east-1')
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=pin)
        self.assertEqual(status, 0)
        fixture.assignment = replace(fixture.assignment, episode='second')
        status, _, errors, _ = fixture.run_fake_gpu(0, pin=pin)
        self.assertEqual(status, 75)
        self.assertIn('The Hana GPU region us-east-1 is busy', errors)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 1)

    def test_the_region_limit_uses_the_configured_value(self) -> None:
        fixture = self.fixture(2)
        pin = gate_pin('', 'us-east-1')
        for episode in ('first', 'second'):
            fixture.assignment = replace(fixture.assignment, episode=episode)
            status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=pin)
            self.assertEqual(status, 0)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 2)

    def test_the_total_claim_limit_accepts_two_and_refuses_a_third(self) -> None:
        fixture = self.fixture()
        for region in ('us-east-1', 'us-east-2'):
            fixture.assignment = replace(fixture.assignment, episode=region)
            status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=gate_pin('', region))
            self.assertEqual(status, 0)
        fixture.assignment = replace(fixture.assignment, episode='third')
        status, _, errors, _ = fixture.run_fake_gpu(0, pin=gate_pin('', 'us-west-2'))
        self.assertEqual(status, 75)
        self.assertIn('All Hana GPU claims are in use', errors)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 2)
