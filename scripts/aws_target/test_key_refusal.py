"""Prove that a refused AWS key stops the controller calls until a person turns the AWS machines off and on."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import redirect_stderr
from decimal import Decimal
from io import StringIO
import json
import subprocess
import sys
from typing import override
from unittest import mock

from scripts.aws_target import aws_target, cloud_gate, cloud_gate_run, hana_placement_adapter, key_refusal
from scripts.aws_target import aws_trial, config, gpu_size_trial, ledger
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable
from scripts.aws_target.controller_lock import LEDGER_MIGRATION_PENDING
from scripts.aws_target.hana_placement import HanaStepRefused
from scripts.aws_target.ledger_test_support import CostFixture, git_only
from scripts.build_targets import target_config
from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.build_queue import placement
from scripts.production import gate

REFUSED_KEY = AwsUnavailable('An error occurred (AuthFailure) when calling the GetCostAndUsage operation: Fixture')


class KeyRefusalTests(CostFixture):
    events: list[str] = []
    refresh_error: Exception | None = None

    @override
    def setUp(self) -> None:
        super().setUp()
        self.events = []
        self.refresh_error = None
        self.switch(gpu='off', gate='on')

    def switch(self, *, gpu: str, gate: str) -> None:
        self.configure_targets(f'enabled.hana-gpu={gpu}')
        self.configure_targets(f'enabled.claude-aws={gate}')

    def refresh(self) -> None:
        self.events.append('refresh')
        if self.refresh_error is not None:
            raise self.refresh_error

    def tick(self, error: StringIO | None = None, *, refresh: Callable[[], object] | None = None) -> int:
        with redirect_stderr(error if error is not None else StringIO()):
            return aws_target.controller_tick(self.settings, self.state, refresh=self.refresh if refresh is None else refresh, clock=lambda: 1000)

    def test_a_refused_key_stops_every_later_call(self) -> None:
        self.refresh_error = REFUSED_KEY
        error = StringIO()
        self.assertEqual(self.tick(error), 1)
        self.assertIn(key_refusal.REFUSED_REASON + ' (AuthFailure)', error.getvalue())
        self.assertEqual(key_refusal.read(self.state), key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        for _tick in range(3):
            self.assertEqual(self.tick(), 0)
        self.assertEqual(self.events, ['refresh'])

    def test_a_refused_key_in_the_account_refresh_stops_every_later_call(self) -> None:
        calls: list[str] = []

        def refuse(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                   env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            _ = capture_output, text, timeout, check, env
            calls.append(arguments[0])
            return subprocess.CompletedProcess(list(arguments), 254, '',
                'An error occurred (UnrecognizedClientException) when calling the GetCostAndUsage operation: Fixture')

        refresh = aws_target.AccountRefresh(self.settings, self.state, execute=refuse).tick
        self.assertEqual(self.tick(refresh=refresh), 1)
        self.assertEqual(key_refusal.read(self.state),
                         key_refusal.KeyRefused('UnrecognizedClientException', 1000, off_seen=False))
        made = len(calls)
        self.assertEqual(self.tick(refresh=refresh), 0)
        self.assertEqual(len(calls), made)

    def test_the_hourly_job_makes_no_call_while_the_record_exists(self) -> None:
        key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        with (mock.patch.object(aws_target, 'snapshot', return_value=0) as prices,
              mock.patch.object(aws_target, 'hours_gap_notices', return_value=0) as hours,
              mock.patch.object(aws_target, 'placement_snapshot') as placement):
            self.assertEqual(aws_target.hourly(self.settings, self.state), 0)
        prices.assert_not_called()
        hours.assert_not_called()
        placement.assert_not_called()

    def test_an_unusable_switch_value_does_not_count_as_off(self) -> None:
        key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        self.switch(gpu='maybe', gate='off')
        self.assertEqual(self.tick(), 0)
        self.assertEqual(key_refusal.read(self.state), key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))

    def test_calls_start_again_only_after_every_machine_is_off_and_then_one_is_on(self) -> None:
        key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        self.switch(gpu='on', gate='on')
        self.assertEqual(self.tick(), 0)
        self.switch(gpu='on', gate='off')
        self.assertEqual(self.tick(), 0)
        self.assertEqual(key_refusal.read(self.state), key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        self.switch(gpu='off', gate='off')
        self.assertEqual(self.tick(), 0)
        self.assertEqual(key_refusal.read(self.state), key_refusal.KeyRefused('AuthFailure', 1000, off_seen=True))
        self.assertEqual(self.events, [])
        self.switch(gpu='off', gate='on')
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.events, ['refresh'])
        self.assertEqual(key_refusal.read(self.state), key_refusal.NoKeyRefusal())

    def test_an_unreadable_record_holds_the_calls(self) -> None:
        _ = (self.state / key_refusal.RECORD_NAME).write_text('not json\n')
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.events, [])

    def test_another_failure_does_not_stop_the_calls(self) -> None:
        self.refresh_error = AwsUnavailable('An error occurred (RequestLimitExceeded) when calling the GetCostAndUsage operation: Fixture')
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.events, ['refresh'] * 2)
        self.assertEqual(key_refusal.read(self.state), key_refusal.NoKeyRefusal())

    def test_the_cloud_gate_route_makes_no_call_while_the_record_exists(self) -> None:
        key_refusal.write(target_config.ssh_target_state_directory('aws'),
                          key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        commands: list[str] = []

        def record(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] != 'git':
                commands.append(arguments[0])
            return git_only(arguments, **options)

        service = mock.Mock(side_effect=AssertionError('A cloud gate service started after a refused key'))
        with mock.patch.object(subprocess, 'run', side_effect=record), redirect_stderr(StringIO()):
            outcome = cloud_gate_run.run(self.root, mode=gate.SuiteMode.GATE, full=False,
                                     module_time_limit_s=1800, service=service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed'))
        service.assert_not_called()
        self.assertEqual(commands, [])

    def test_the_hana_gpu_route_refuses_its_step_while_the_record_exists(self) -> None:
        self.switch(gpu='on', gate='on')
        self.configure_gate('hana_gpu_repository=hana\ntest_machines=g6.2xlarge gpu 8')
        directory = target_config.ssh_target_state_directory('aws')
        directory.mkdir(parents=True, exist_ok=True)
        _ = (directory / 'gate-deployment.json').write_text(json.dumps({'gpu_instance_types': ['g6.2xlarge']}) + '\n')
        transport = HanaGpuNextestTransport(self.root / 'cloud_gate.conf', 'hana-gpu')
        self.assertEqual(hana_placement_adapter.gpu_setup(transport), ('g6.2xlarge',))
        self.assertEqual(hana_placement_adapter.gpu_step(transport, 'hana', '', 'test', ()), placement.AllowedHost())
        key_refusal.write(directory, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        self.assertEqual(hana_placement_adapter.gpu_setup(transport), HanaStepRefused(key_refusal.REFUSED_REASON))
        self.assertEqual(hana_placement_adapter.gpu_step(transport, 'hana', '', 'test', ()),
                         placement.FixedExclusion(key_refusal.REFUSED_REASON))

    def test_the_cloud_gate_off_cleanup_waits_while_the_record_exists(self) -> None:
        self.switch(gpu='off', gate='off')
        directory = target_config.ssh_target_state_directory('aws')
        service = mock.Mock(side_effect=AssertionError('A cloud gate service started after a refused key'))
        with mock.patch.object(cloud_gate_run, 'end_open_gates') as cleanup, redirect_stderr(StringIO()):
            _ = cloud_gate_run.run(self.root, mode=gate.SuiteMode.GATE, full=False,
                                   module_time_limit_s=1800, service=service)
            self.assertEqual(cleanup.call_count, 1)
            key_refusal.write(directory, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
            outcome = cloud_gate_run.run(self.root, mode=gate.SuiteMode.GATE, full=False,
                                         module_time_limit_s=1800, service=service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined(target_config.CLOUD_GATE_OFF_REASON, 'aws_closed'))
        self.assertEqual(cleanup.call_count, 1)
        service.assert_not_called()

    def test_a_refused_key_stops_reconciliation_for_a_pending_gpu_cleanup(self) -> None:
        directory = target_config.ssh_target_state_directory('aws')
        pending = ledger.GateCleanupPending(ledger.GateCleanupTargets('us-east-1', ('i-fixture',)))
        booking = ledger.GateReservation('attempt', 1000, 2000, Decimal(1), Decimal(1), cleanup=pending)
        with (mock.patch.object(gpu_size_trial, 'read_assigned_gpu_bookings', return_value=(booking,)),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as start):
            gpu_size_trial.request_assigned_gpu_cleanup('trial')
            start.assert_called_once()
            key_refusal.write(directory, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
            gpu_size_trial.request_assigned_gpu_cleanup('trial')
            start.assert_called_once()

    def test_a_refused_key_stops_a_prepared_hana_gpu_trial(self) -> None:
        folder = config.gpu_trial_root() / 'trial'
        folder.mkdir(parents=True)
        execute = mock.Mock(return_value=0)
        identity = gpu_size_trial.ValidatedManifestIdentity(folder.name, '0' * 64, (0, 0, 0, 0, 0), folder)
        request = {'arguments': ['--workspace'], 'instance_types': ['g6.2xlarge']}
        prepared = gpu_size_trial.ValidatedTrialManifest({'hana_nextest': request}, identity)
        with mock.patch.object(gpu_size_trial, 'validate_prepared', return_value=prepared):
            self.assertEqual(gpu_size_trial.start_service(folder, self.state, self.settings, execute), 0)
            execute.assert_called_once()
            key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
            with self.assertRaises(ValueError) as refusal:
                _ = gpu_size_trial.start_service(folder, self.state, self.settings, execute)
            self.assertEqual(str(refusal.exception), key_refusal.REFUSED_REASON)
            execute.assert_called_once()

    def assert_gpu_service_refused(self, mode: str) -> None:
        folder = config.gpu_trial_root() / 'trial'
        folder.mkdir(parents=True)
        arguments = [mode, str(folder), '--directory', str(self.state), '--settings', str(self.settings)]
        key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
        with (mock.patch.object(gpu_size_trial, 'gate_deployment'),
              mock.patch.object(gpu_size_trial, 'cleanup_trial_id', return_value=folder.name),
              mock.patch.object(gpu_size_trial.GpuTrialWorker, 'execute') as execute,
              mock.patch.object(gpu_size_trial.GpuTrialWorker, 'cleanup', return_value=False) as cleanup,
              redirect_stderr(StringIO()) as errors):
            status = gpu_size_trial.main(arguments)
        execute.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn(key_refusal.REFUSED_REASON, errors.getvalue())

    def test_a_refused_key_stops_the_gpu_worker_at_service_entry(self) -> None:
        self.assert_gpu_service_refused('--worker')

    def test_a_refused_key_stops_gpu_cleanup_at_service_entry(self) -> None:
        self.assert_gpu_service_refused('--cleanup')

    def test_a_refused_key_stops_cloud_gate_reconciliation_at_service_entry(self) -> None:
        ledger.CostLedger(self.state).record_inventory(ledger.ResourceInventory(999, (), 'fixture', builder_removed=True))
        arguments = ['cloud_gate', '--reconcile', '--directory', str(self.state), '--settings', str(self.settings)]
        with (mock.patch.object(sys, 'argv', arguments),
              mock.patch.object(cloud_gate, 'cleanup_attempts') as reconcile,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(cloud_gate.main(), 0)
            reconcile.assert_called_once()
            key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 1000, off_seen=False))
            status = cloud_gate.main()
            reconcile.assert_called_once()
            self.assertEqual(status, 1)
            self.assertIn(key_refusal.REFUSED_REASON, errors.getvalue())
            (self.state / LEDGER_MIGRATION_PENDING).touch()
            self.assertEqual(cloud_gate.main(), 1)
            reconcile.assert_called_once()
            self.assertEqual(errors.getvalue().count(key_refusal.REFUSED_REASON), 2)

    def worker_with_expired_gate(self) -> cloud_gate.GateWorker:
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(999, (), 'fixture', builder_removed=True))
        book.observe(ledger.InstanceObservation(999, 'terminated', 'fixture'))
        booking = ledger.GateReservation('expired', 1000, 2200, Decimal('.8'), Decimal('.02'), region='us-east-1')
        self.assertIsInstance(book.reserve_gate(self.settings, booking), ledger.GateReserved)
        with mock.patch('time.time', return_value=1000):
            book.resolve_gate('expired', ledger.GateRunning('i-expired'), instance_type='m7a.8xlarge')
        key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', 2000, off_seen=False))

        def refuse_call(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.fail(f'AWS call after key refusal: {arguments}')

        api = AwsCli('fixture', 'us-east-1', 1, execute=refuse_call)
        return cloud_gate.GateWorker(api, book, self.settings, self.root / 'sidecar', clock=lambda: 2201)

    def test_a_refused_key_stops_the_expired_trial_sweep(self) -> None:
        worker = self.worker_with_expired_gate()
        current = self.state / 'paired-trials' / 'current'
        expired = current.parent / 'previous' / 'expired'
        current.mkdir(parents=True)
        expired.mkdir(parents=True)
        cloud_gate.save(expired / 'request.json', {'attempt': 'expired', 'expires': 2200})
        with mock.patch.object(aws_trial, 'AwsCli', return_value=worker.api), redirect_stderr(StringIO()) as errors:
            self.assertEqual(aws_trial.coordinate_trial(current, self.state, self.settings), 1)
        self.assertIn(key_refusal.REFUSED_REASON, errors.getvalue())

    def test_a_refused_key_stops_paired_trial_reconciliation(self) -> None:
        worker = self.worker_with_expired_gate()
        with self.assertRaises(AwsUnavailable) as refusal:
            aws_trial.reserve_trial(worker, [{'attempt': 'base'}, {'attempt': 'changed'}])
        self.assertEqual(str(refusal.exception), key_refusal.REFUSED_REASON)

    def test_a_refused_key_stops_reconciliation_after_a_service_timeout(self) -> None:
        worker = self.worker_with_expired_gate()
        with (mock.patch.object(cloud_gate, 'start_reconcile_service',
                                side_effect=subprocess.TimeoutExpired('systemd-run', 1)) as start,
              redirect_stderr(StringIO()), self.assertRaises(AwsUnavailable) as refusal):
            worker.start_reconcile()
        start.assert_called_once()
        self.assertEqual(str(refusal.exception), key_refusal.REFUSED_REASON)
