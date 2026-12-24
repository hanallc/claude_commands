"""Check inactive Hana placement with private journals and fake provider evidence."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
from typing import cast, final, override
import unittest
from unittest import mock

from scripts.aws_target import config as aws_config
from scripts.build_queue import execution_identity
from scripts.aws_target import gpu_trial_records
from scripts.aws_target import hana_placement as hana, hana_placement_adapter as adapter, ledger
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope, OutsideDailyLimit
from scripts.aws_target.gate_pin import NO_PIN, GatePin, Pinned, gate_pin
from scripts.aws_target.ledger_test_support import CostFixture
from scripts.build_targets import build_targets, target_config
from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.build_queue import admission_protocol as wire, admission_records as records, placement
from scripts.buildlog import store
from scripts.lib import process_start
from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
from scripts.mac_test import claim_state, eligibility, mac_test
from scripts.build_hold.owning_session import OwningSession
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture


REPOSITORY = Path(__file__).resolve().parents[2]
KEY = 'https://github.com/hanallc/hana'
PREVIEW_SECONDS = 2


@final
class HanaGpuPlacementTests(CostFixture):
    package = 'hana_mimesis_tools'
    command = ('cargo', 'nextest', 'run', '--profile', 'ci', '--no-fail-fast', '--workspace',
               '--test', 'shader_variants', '-E', 'package(hana_mimesis_tools)')
    assignment: placement.PlacementAssignment
    gpu_settings = Path()
    account_dir = Path()
    trials = Path()
    grants = Path()

    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.assignment = placement.PlacementAssignment('', '', placement.PlacementDestination(
            'ssh', 'hana-gpu', 'hana-gpu', claim_state.WHOLE_MAC), execution_identity.SourceKeyUnavailable('fixture'),
            placement.SubmittingOwner('', 0, ''), OwningSession('fixture-session'), 0)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.gpu_settings = self.root / 'cloud_gate.conf'
        self.account_dir = self.root / 'targets/aws'
        self.trials = self.root / 'trials'
        gpu_target = target_config.SshTarget('hana-gpu', 'linux', self.gpu_settings)
        _ = self.gpu_settings.write_text(
            'execution_transport=hana-gpu\n'
            + f'hana_gpu_repository={KEY}\ntest_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n'
            + 'machines=c7a.4xlarge cpu 16\n'
            + '# range: 1..60\napi_timeout_s=30\n')
        self.account_dir.mkdir(parents=True)
        self.grants = self.account_dir / 'gate-deployment.json'
        _ = self.grants.write_text(json.dumps({'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge'],
                                              'instance_types': ['c7a.4xlarge']}))
        _ = write_config_fixture(self.root / 'build_targets.conf',
            'targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n'
            + 'pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n'
            + f'settings.hana-gpu={gpu_target.settings}\n' + UNREACHABLE_WAIT_FIXTURE)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'CONF_DIR': str(self.root)})))
        _ = self.enterContext(mock.patch.object(eligibility, 'repository_identity',
            return_value=eligibility.KnownRepository('hana', KEY)))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': str(self.account_dir.parent)})))
        pid = os.getpid()
        process = process_start.process_start(pid)
        assert isinstance(process, process_start.Started)
        self.assignment = placement.PlacementAssignment('episode', 'attempt',
            placement.PlacementDestination('ssh', 'hana-gpu', 'hana-gpu', claim_state.RepositoryScope('hana', KEY), 1),
            execution_identity.SourceKeyKnown('source'), placement.SubmittingOwner(store.host_name(), pid, process.start),
            OwningSession('fixture-session'), 0)

    def candidate(self, *, command: tuple[str, ...] = command,
                  kind: placement.CommandKind = 'test') -> placement.PlacementCandidate:
        from scripts.direct.step_selection import Pinned

        constraints = build_targets.fixed_placement_constraints(
            self.root, self.package, kind, command, self.assignment.session, self.assignment.source_key,
            selection=Pinned('hana-gpu'))
        return next(candidate for candidate in constraints.candidates if candidate.destination.target == 'hana-gpu')

    def test_admits_pinned_nextest_commands_in_one_slot(self) -> None:
        from scripts.aws_target import gpu_size_trial

        prefix = ('cargo', 'nextest', 'run')
        workspace = ('--no-fail-fast', '--workspace')
        package = f'package({self.package})'
        sizes = ('g4dn.2xlarge', 'g6.2xlarge')
        cases: tuple[tuple[str, placement.CommandKind, tuple[str, ...]], ...] = (
            ('workspace', 'test', (*workspace, '--tests', '--no-tests=warn')),
            ('package', 'test', (*workspace, '--lib', '-E', package, '--no-tests=warn')),
            ('GPU groups', 'test', (*workspace, '--lib', '-E',
                f'{package} & (group(=gpu) | group(/^gpu-/))', '--no-tests=warn')),
            ('integration target', 'test', (*workspace, '--test', 'another_test', '-E', package)),
            ('names, ignored tests and features', 'test', (
                *workspace, '--lib', '-E', f'{package} & (test(draws) | test(loads))',
                '--features', f'{self.package}/fixture', '--run-ignored', 'only')),
            ('profile', 'test', self.command[3:]),
            ('final test', 'final', ('--workspace', '--tests')),
        )
        for name, kind, arguments in cases:
            with self.subTest(case=name):
                command = (*prefix, *arguments)
                candidate = self.candidate(kind=kind, command=command)
                self.assertEqual(candidate.eligibility, placement.AllowedHost())
                self.assertEqual(candidate.destination, self.assignment.destination)
                self.assertEqual(adapter.gpu_request(kind, command, sizes, NO_PIN, COUNTED_IN_DAILY_LIMIT),
                                 gpu_size_trial.HanaGpuRequest(arguments, sizes))
        routed = build_targets.fixed_placement_constraints(
            self.root, self.package, 'test', self.command, self.assignment.session, self.assignment.source_key)
        self.assertEqual([item.destination.target for item in routed.candidates], ['natedev'])
        for flag in ('--manifest-path', '--config', '--target-dir', '--fix'):
            with self.subTest(flag=flag):
                option = flag if flag == '--fix' else flag + '=fixture'
                self.assertEqual(self.candidate(command=(*self.command, option)).eligibility,
                                 placement.FixedExclusion('Hana refuses repair flags and command path overrides'))

    def test_fixed_gpu_policy_checks_the_grant_types_and_standard_spot_price_caps(self) -> None:
        from scripts.aws_target import gpu_size_trial
        from scripts.lib import conf

        grants = self.grants.read_text()
        _ = self.grants.write_text(json.dumps({'gpu_instance_types': ['g6.2xlarge']}))
        self.assertEqual(self.candidate().eligibility, placement.FixedExclusion(adapter.GPU_SETUP_REQUIRED))
        cargo = ('cargo', 'check', '--workspace')
        _ = self.grants.write_text(json.dumps({'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge', 'c7a.4xlarge']}))
        self.assertEqual(self.candidate(kind='check', command=cargo).eligibility,
                         placement.FixedExclusion(adapter.GPU_SETUP_REQUIRED))
        _ = self.grants.write_text(grants)
        _ = write_config_fixture(self.root / 'build_targets.conf', 'cap.hana-gpu.hana=0\n')
        request = gpu_size_trial.HanaGpuRequest(('--workspace',), ('c7a.4xlarge',),
            step=gpu_size_trial.CargoStep('check'))
        with self.assertRaisesRegex(conf.Unusable, 'cap.hana-gpu.hana') as refusal:
            _ = gpu_size_trial.hana_nextest_limits(request)
        self.assertEqual(self.candidate(kind='check', command=cargo).eligibility,
                         placement.FixedExclusion(str(refusal.exception)))

    def test_gpu_and_cpu_claims_share_the_four_place_hana_lane(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf',
            'lanes.hana-gpu.hana=4\nlanes.hana-gpu.hana.gpu_tests=4\n')
        three = ('Hana GPU check', 'Hana GPU test', 'Hana GPU build')
        for gpu_tests in (True, False):
            self.assertEqual(adapter.hana_claim_refusal(three, gpu_tests=gpu_tests), '')
            self.assertEqual(adapter.hana_claim_refusal((*three, 'Hana GPU test'), gpu_tests=gpu_tests),
                             'All Hana GPU claims are in use')

    def test_hana_routes_skip_off_gpu_and_cpu_types(self) -> None:
        _ = self.gpu_settings.write_text(self.gpu_settings.read_text().replace(
            'g6.2xlarge gpu 8', 'g6.2xlarge gpu 8, g6.4xlarge gpu 16 off').replace(
            'c7a.4xlarge cpu 16', 'c7a.4xlarge cpu 16, m7a.4xlarge cpu 16 off'))
        transport = HanaGpuNextestTransport(self.gpu_settings, 'hana-gpu')
        self.assertEqual(adapter.gpu_setup(transport), ('g4dn.2xlarge', 'g6.2xlarge'))
        self.assertEqual(adapter.gpu_setup(transport, standard_spot=True), ('c7a.4xlarge',))

    def test_live_setup_checks_the_switch_and_lane_for_gpu_and_standard_spot(self) -> None:
        registry = self.root / 'build_targets.conf'
        transport = HanaGpuNextestTransport(self.gpu_settings, 'hana-gpu')
        for overrides in ('enabled.hana-gpu=off\n', 'enabled.hana-gpu=on\nlanes.hana-gpu.hana=0\n'):
            with self.subTest(overrides=overrides):
                _ = write_config_fixture(registry, overrides)
                self.assertEqual(self.candidate().eligibility, placement.AllowedHost())
                self.assertEqual(self.candidate(kind='check', command=('cargo', 'check')).eligibility,
                                 placement.AllowedHost())
                self.assertEqual(adapter.gpu_setup(transport), hana.HanaStepRefused(adapter.GPU_SETUP_REQUIRED))
                self.assertEqual(adapter.gpu_setup(transport, standard_spot=True),
                                 hana.HanaStepRefused(adapter.GPU_SETUP_REQUIRED))

    def check_setup_read(self, refusal: Callable[[], str]) -> None:
        """Check a read of the target with the GPU test lane open and closed. An empty refusal means usable."""
        registry = self.root / 'build_targets.conf'
        transport = HanaGpuNextestTransport(self.gpu_settings, 'hana-gpu')
        gpu_only = json.dumps({'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge']})
        checks_only = json.dumps({'instance_types': ['c7a.4xlarge']})
        both = self.grants.read_text()
        for lanes, grants, expected in (
                (4, both, ''), (4, gpu_only, ''), (4, checks_only, adapter.GPU_SETUP_REQUIRED),
                (0, both, ''), (0, checks_only, ''), (0, gpu_only, adapter.GPU_SETUP_REQUIRED)):
            with self.subTest(gpu_test_lanes=lanes, grants=grants):
                _ = write_config_fixture(registry, f'lanes.hana-gpu.hana.gpu_tests={lanes}\n')
                _ = self.grants.write_text(grants)
                self.assertEqual(refusal(), expected)
        self.assertEqual(adapter.gpu_setup(transport), hana.HanaStepRefused(adapter.GPU_SETUP_REQUIRED))
        _ = write_config_fixture(registry, 'lanes.hana-gpu.hana=0\nlanes.hana-gpu.hana.gpu_tests=0\n')
        _ = self.grants.write_text(both)
        self.assertEqual(refusal(), adapter.GPU_SETUP_REQUIRED)

    def test_target_state_uses_the_check_setup_when_the_gpu_test_lane_is_closed(self) -> None:
        from scripts.build_targets import targets

        target = target_config.SshTarget('hana-gpu', 'linux', self.gpu_settings)

        def refusal() -> str:
            state = build_targets.target_state(target)
            return state.reason if isinstance(state, targets.Unreachable) else ''

        with mock.patch.object(targets, 'target_state', return_value=targets.Free()):
            self.check_setup_read(refusal)

    def test_machine_watch_uses_the_check_setup_when_the_gpu_test_lane_is_closed(self) -> None:
        from scripts.build_targets import targets
        from scripts.buildlog import machine_watch

        target = target_config.SshTarget('hana-gpu', 'linux', self.gpu_settings)
        transport = HanaGpuNextestTransport(self.gpu_settings, 'hana-gpu')

        def refusal() -> str:
            found = machine_watch.unusable(target, transport)
            if not isinstance(found, machine_watch.Outage):
                return ''
            assert isinstance(found.cause, machine_watch.Unusable)
            return found.cause.reason

        with (mock.patch.object(targets, 'ssh_target_state', return_value=targets.Free()),
              mock.patch.object(machine_watch, 'refused_credential', return_value=machine_watch.USABLE)):
            self.check_setup_read(refusal)

    def run_fake_gpu(self, code: int | str | TypeError, *, error_after_service: bool = False,
                     confirm_cleanup: bool = True, refuse_start: bool = False,
                     report_unavailable: bool = False, refuse_release: bool = False, pin: GatePin = NO_PIN,
                     daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT, requests: list[object] | None = None,
                     kind: str = 'test', command: tuple[str, ...] = command
                     ) -> tuple[int, str, str, wire.ExecutionReport]:
        from contextlib import redirect_stdout
        from scripts.aws_target import gpu_size_trial
        from scripts.build_queue import admission_client
        from scripts.buildlog import treekey
        from scripts.copies import copies

        claim_id = execution_identity.assigned_claim_id(self.assignment.episode, self.assignment.attempt)
        reference = placement.ProviderClaimReference('ssh', 'hana-gpu', self.assignment.destination.scope,
                                                      claim_id, self.assignment.episode, self.assignment.attempt)
        reports: list[wire.ExecutionReport] = []
        result = self.root / 'gpu-result'
        sidecar = self.root / 'gpu-progress.json'
        stdout, stderr = StringIO(), StringIO()
        real_run = gpu_size_trial.run_nextest
        real_unlink = Path.unlink
        claim_path = mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope)

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if refuse_release and path == claim_path:
                raise PermissionError('The fixture cannot remove the GPU claim')
            real_unlink(path, missing_ok=missing_ok)

        def run(repo: Path, commit: str, request: gpu_size_trial.HanaGpuRequest, *,
                launch: gpu_size_trial.AssignedHanaGpuLaunch) -> gpu_size_trial.HanaGpuNextestResult:
            self.assertEqual((repo, commit, launch.trial), (self.root, 'captured', claim_id))
            self.assertEqual(launch.sidecar, sidecar)
            if requests is not None:
                requests.append(request)
            if refuse_start:
                def refuse(_folder: Path, _directory: Path, _settings: Path,
                           _execute: Callable[[Sequence[str]], int], *, assigned: bool) -> int:
                    self.assertTrue(assigned)
                    launch.before_service()
                    self.assertFalse(gpu_size_trial.assigned_gpu_cleanup_pending(claim_id))
                    return 1

                with (mock.patch.object(gpu_size_trial, 'prepare_locked'),
                      mock.patch.object(gpu_size_trial, 'start_service', new=refuse)):
                    return real_run(repo, commit, request, launch=launch)
            launch.before_service()
            self.assertFalse(gpu_size_trial.assigned_gpu_cleanup_pending(claim_id))
            if not isinstance(code, TypeError) or error_after_service:
                gpu_size_trial.confirm_assigned_gpu_service(claim_id)
                self.assertTrue(gpu_size_trial.assigned_gpu_cleanup_pending(claim_id))
                if confirm_cleanup:
                    receipt = gpu_trial_records.cleanup_receipt(self.trials / claim_id)
                    receipt.parent.mkdir(parents=True)
                    _ = receipt.write_text(json.dumps({'trial': claim_id}))
            if isinstance(code, TypeError):
                raise code
            if isinstance(code, str):
                raise ValueError(code)
            return gpu_size_trial.HanaGpuNextestResult('cloud-attempt', commit, 'tree', code, 'output\n', 'diagnostics\n')

        def report(request: wire.ExecutionReport) -> wire.DispatchStatus:
            reports.append(request)
            self.assertIn('outcome=', result.read_text())
            if report_unavailable:
                self.assertEqual(stdout.getvalue(), 'output\n')
                self.assertEqual(stderr.getvalue(), 'diagnostics\n')
                raise wire.AdmissionUnavailable('fixture queue outage')
            state = (placement.ClosedAssignment('completed')
                     if isinstance(request.outcome, placement.AttemptCompleted)
                     and isinstance(request.path, placement.DispatchPathSettled)
                     else placement.CurrentAssignment())
            return wire.DispatchStatus(self.assignment, state, placement.PermissionConsumed(0))

        with (mock.patch.object(treekey, 'tree_key', return_value='source'),
                mock.patch.object(copies, 'capture_source', return_value='captured'),
                mock.patch.object(gpu_size_trial, 'run_nextest', new=run),
                mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.trials),
                mock.patch.object(admission_client, 'consume_permission', return_value=wire.FirstAuthorization(
                    self.assignment, reference, str(sidecar))),
                mock.patch.object(admission_client, 'report_execution', new=report),
                mock.patch.object(Path, 'unlink', new=unlink),
                redirect_stdout(stdout), redirect_stderr(stderr)):
            status = adapter.run_gpu_assignment(self.assignment, self.root, self.package, command, result,
                                                kind=kind, pin=pin, daily_limit=daily_limit)
        self.assertIn('outcome=', result.read_text())
        self.assertEqual(adapter.gpu_claim_pending('hana-gpu', claim_id), refuse_release or not confirm_cleanup)
        self.assertEqual(len(reports), 1)
        return status, stdout.getvalue(), stderr.getvalue(), reports[0]

    def test_returns_the_pass_or_fail_status_and_output(self) -> None:
        for code in (0, 100):
            with self.subTest(code=code):
                status, stdout, stderr, report = self.run_fake_gpu(code)
                self.assertEqual((status, stdout, stderr), (code, 'output\n', 'diagnostics\n'))
                self.assertEqual(report.outcome, placement.AttemptCompleted(code))
                self.assertEqual(report.path, placement.DispatchPathSettled())
                with mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.trials):
                    folder = self.trials / execution_identity.assigned_claim_id(self.assignment.episode, self.assignment.attempt)
                    receipt = gpu_trial_records.cleanup_receipt(folder)
                    receipt.unlink()
                    receipt.parent.rmdir()

    def test_a_pinned_box_type_region_and_daily_limit_words_reach_the_gpu_request(self) -> None:
        from scripts.aws_target import gpu_size_trial

        requests: list[object] = []
        words = OutsideDailyLimit('nate allows this Hana GPU run')
        status, _, _, _ = self.run_fake_gpu(0, pin=gate_pin('g6.2xlarge', 'eu-west-3'), daily_limit=words,
                                            requests=requests)
        self.assertEqual(status, 0)
        self.assertEqual(requests, [gpu_size_trial.HanaGpuRequest(
            self.command[3:], ('g6.2xlarge',), Pinned('eu-west-3'), words)])
        self.assertEqual(adapter.pinned_gpu_types(('g4dn.2xlarge', 'g6.2xlarge'), NO_PIN), ('g4dn.2xlarge', 'g6.2xlarge'))
        with self.assertRaisesRegex(ValueError, r'--box-type g5\.xlarge is not a granted Hana GPU type \(g4dn\.2xlarge, g6\.2xlarge\)'):
            _ = adapter.pinned_gpu_types(('g4dn.2xlarge', 'g6.2xlarge'), gate_pin('g5.xlarge', ''))
        for pin in ('c7a.4xlarge', 'g6.2xlarge'):
            with self.subTest(final_pin=pin), mock.patch.dict(os.environ, {'BUILDLOG_VERIFY_VERB': 'final'}):
                requests.clear()
                status, stdout, stderr, report = self.run_fake_gpu(0, pin=gate_pin(pin, ''), requests=requests,
                    kind='check', command=('cargo', 'check', '--workspace', '--all-targets'))
                self.assertEqual((status, stdout, requests), (75, '', []))
                self.assertIn('Hana final cannot use --box-type', stderr)
                self.assertEqual(report.evidence, execution_identity.ExecutionNotStarted())
                self.assertEqual(report.path, placement.DispatchPathSettled())
        cpu_command = ('env', 'HANA_GPU_TEST_MODE=none', *self.command, '-E', 'not (group(=gpu) | group(/^gpu-/))')
        requests.clear()
        status, stdout, stderr, report = self.run_fake_gpu(0, pin=gate_pin('g6.2xlarge', ''),
                                                          command=cpu_command, requests=requests)
        self.assertEqual((status, stdout, requests), (75, '', []))
        self.assertIn('--box-type g6.2xlarge is not a granted Hana GPU type (c7a.4xlarge)', stderr)
        self.assertEqual(report.evidence, execution_identity.ExecutionNotStarted())
        self.assertEqual(report.path, placement.DispatchPathSettled())

    def test_nextest_mode_selects_the_granted_spot_types(self) -> None:
        from scripts.aws_target import gpu_size_trial

        _ = write_config_fixture(self.root / 'build_targets.conf', 'cap.hana-gpu.hana.gpu_tests=0.25\n')
        with self.gpu_settings.open('a') as config:
            _ = config.write('hana_gpu_spot_max_usd_per_hour={"g4dn.2xlarge":0.24,"g6.2xlarge":0.29}\n'
                             + '# range: 0.01..6\ngpu_size_trial_limit_usd=6\n'
                             + '# whole: 10..120\nhana_gpu_lifetime_minutes=90\n')
        for mode, types in (('none', ('c7a.4xlarge',)), ('only', ('g4dn.2xlarge', 'g6.2xlarge'))):
            with self.subTest(mode=mode):
                exclusion = ('-E', 'not (group(=gpu) | group(/^gpu-/))') if mode == 'none' else ()
                command = ('env', f'HANA_GPU_TEST_MODE={mode}', *self.command, *exclusion)
                grants = self.grants.read_text()
                key = 'instance_types' if mode == 'none' else 'gpu_instance_types'
                _ = self.grants.write_text(json.dumps({key: list(types)}))
                self.assertEqual(self.candidate(command=command).eligibility, placement.AllowedHost())
                requests: list[object] = []
                pin = gate_pin('c7a.4xlarge', '') if mode == 'none' else NO_PIN
                status, _, stderr, _ = self.run_fake_gpu(0, requests=requests, command=command, pin=pin)
                self.assertEqual(status, 0, stderr)
                request, = requests
                self.assertIsInstance(request, gpu_size_trial.HanaGpuRequest)
                assert isinstance(request, gpu_size_trial.HanaGpuRequest)
                self.assertEqual(request.instance_types, types)
                self.assertEqual(request.fields()['gpu_test_mode'], mode)
                self.assertEqual(request.arguments, (*self.command[3:], *exclusion))
                self.assertEqual(gpu_size_trial.nextest_request({'hana_nextest': request.fields()}), request)
                caps = {'c7a.4xlarge': Decimal('0.25')} if mode == 'none' else {
                    'g4dn.2xlarge': Decimal('0.24'), 'g6.2xlarge': Decimal('0.25')}
                self.assertEqual(gpu_size_trial.hana_nextest_limits(request).spot_max_usd_per_hour, caps)
                claim = execution_identity.assigned_claim_id(self.assignment.episode, self.assignment.attempt)
                with mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.trials):
                    receipt = gpu_trial_records.cleanup_receipt(self.trials / claim)
                    receipt.unlink()
                    receipt.parent.rmdir()
                _ = self.grants.write_text(grants)

    def test_hana_refuses_an_off_box_type(self) -> None:
        _ = self.gpu_settings.write_text(self.gpu_settings.read_text().replace(
            'g6.2xlarge gpu 8', 'g6.2xlarge gpu 8 off'))
        requests: list[object] = []
        status, stdout, stderr, report = self.run_fake_gpu(0, pin=gate_pin('g6.2xlarge', ''), requests=requests)
        self.assertEqual((status, stdout, requests), (75, '', []))
        self.assertIn('--box-type g6.2xlarge is off in cloud_gate.conf', stderr)
        self.assertEqual(report.evidence, execution_identity.ExecutionNotStarted())

    def test_a_cargo_kind_sends_its_judgment_to_a_standard_spot_box(self) -> None:
        from scripts.aws_target import gpu_size_trial

        sizes = ('g4dn.2xlarge', 'g6.2xlarge')
        cases: tuple[tuple[str, placement.CommandKind, str, tuple[str, ...], tuple[str, ...]], ...] = (
            ('check', 'check', 'check', ('cargo',), ('--workspace', '--all-targets', '--keep-going')),
            ('build', 'build', 'build', ('cargo',), ('--workspace',)),
            ('doc', 'doc', 'doc', adapter.GPU_DOC_PREFIX + ('cargo',), ('--workspace', '--no-deps')),
            ('lint', 'lint', 'clippy', ('cargo',), ('--workspace', '--all-targets', '--all-features')),
            ('example', 'example', 'clippy', ('cargo',), ('--examples', '--workspace')),
            ('final check', 'final', 'check', ('cargo',), ('--workspace', '--all-targets')),
        )
        for name, kind, verb, prefix, arguments in cases:
            with self.subTest(case=name):
                command = (*prefix, verb, *arguments)
                self.assertEqual(self.candidate(kind=kind, command=command).eligibility, placement.AllowedHost())
                self.assertEqual(adapter.gpu_request(kind, command, sizes, NO_PIN, COUNTED_IN_DAILY_LIMIT),
                                 gpu_size_trial.HanaGpuRequest(arguments, sizes, step=gpu_size_trial.CargoStep(verb)))
                cargo_requests: list[object] = []
                status, _, _, _ = self.run_fake_gpu(0, requests=cargo_requests, kind=kind, command=command)
                self.assertEqual(status, 0)
                self.assertEqual(cargo_requests, [
                    gpu_size_trial.HanaGpuRequest(arguments, ('c7a.4xlarge',), step=gpu_size_trial.CargoStep(verb))])
                claim_id = execution_identity.assigned_claim_id(self.assignment.episode, self.assignment.attempt)
                with mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.trials):
                    receipt = gpu_trial_records.cleanup_receipt(self.trials / claim_id)
                    receipt.unlink()
                    receipt.parent.rmdir()
        self.assertEqual(self.candidate(kind='lint', command=('cargo', 'mend')).eligibility,
                         placement.FixedExclusion(adapter.GPU_MEND_REFUSED))
        self.assertEqual(self.candidate(kind='lint', command=('cargo', 'clippy', '--fix')).eligibility,
                         placement.FixedExclusion('Hana refuses repair flags and command path overrides'))
        requests: list[object] = []
        status, _, _, _ = self.run_fake_gpu(0, requests=requests, kind='lint',
                                            command=('cargo', 'clippy', '--workspace', '--', '-D', 'warnings'))
        self.assertEqual(status, 0)
        self.assertEqual(requests, [gpu_size_trial.HanaGpuRequest(
            ('--workspace', '--', '-D', 'warnings'), ('c7a.4xlarge',), step=gpu_size_trial.CargoStep('clippy'))])

    def test_gpu_cargo_command_takes_direct_judgments_only(self) -> None:
        prefix = adapter.GPU_DOC_PREFIX
        accepted = [('check', ('cargo', 'check', '--workspace'), adapter.GpuCargoCommand('check', ('--workspace',))),
                    ('build', ('/nix/store/x/bin/cargo', 'build'), adapter.GpuCargoCommand('build', ())),
                    ('doc', (*prefix, 'cargo', 'doc', '--no-deps'), adapter.GpuCargoCommand('doc', ('--no-deps',))),
                    ('example', ('cargo', 'clippy', '--examples'), adapter.GpuCargoCommand('clippy', ('--examples',)))]
        for kind, command, expected in accepted:
            with self.subTest(kind=kind):
                self.assertEqual(adapter.gpu_cargo_command(kind, command), expected)
        refused = [('lint', ('cargo', 'mend'), adapter.GPU_MEND_REFUSED),
                   ('check', ('cargo', 'build'), 'The Hana GPU box runs check only as a direct cargo check command'),
                   ('lint', ('cargo', 'clippy', '--fix'), 'Hana refuses repair flags and command path overrides'),
                   ('build', ('cargo', 'build', '--target-dir=x'), 'Hana refuses repair flags and command path overrides')]
        for kind, command, reason in refused:
            with self.subTest(command=command):
                self.assertEqual(adapter.gpu_cargo_command(kind, command), hana.HanaStepRefused(reason))

    def test_reports_infrastructure_refusal_after_cleanup(self) -> None:
        status, stdout, stderr, report = self.run_fake_gpu('Spot capacity unavailable')
        self.assertEqual((status, stdout), (125, ''))
        self.assertIn('Spot capacity unavailable', stderr)
        self.assertEqual(report.outcome, placement.AttemptDeclined('Spot capacity unavailable'))
        self.assertEqual(report.path, placement.DispatchPathSettled())

    def test_capacity_taken_after_assignment_returns_to_the_gpu_wait(self) -> None:
        from scripts.direct.runner_result import UsableRunnerResult, read_result

        owner = self.assignment.owner
        scope = self.assignment.destination.scope
        held = claim_state.HeldClaim(scope, self.root / 'other.json', {
            'claim_id': 'other', 'episode': 'other', 'attempt': 'other', 'submitting_session': 'other',
            'pid': owner.pid, 'proc_start': owner.start_time, 'what': 'Hana GPU test',
            'worktree': str(self.root), 'since': '2026-01-01T00:00:00Z',
        })
        cases = (
            (1, 1, placement.HANA_GPU_RUN_LIMIT_WAIT, placement.HANA_GPU_RUN_LIMIT_WAIT),
            (2, 1, 'All Hana GPU test claims are in use', 'busy'),
        )
        for total_limit, test_limit, detail, reason in cases:
            with self.subTest(total_limit=total_limit, test_limit=test_limit):
                _ = write_config_fixture(self.root / 'build_targets.conf',
                    f'lanes.hana-gpu.hana={total_limit}\nlanes.hana-gpu.hana.gpu_tests={test_limit}\n')
                requests: list[object] = []
                with mock.patch.object(gpu_trial_records, 'live_gpu_claims', return_value=(held,)):
                    status, _, stderr, report = self.run_fake_gpu(0, requests=requests)
                self.assertEqual(requests, [])
                self.assertIn(detail, stderr)
                self.assertEqual(status, 75)
                self.assertEqual(report.outcome, placement.PrelaunchRefused(reason))
                self.assertEqual(report.evidence, execution_identity.ExecutionNotStarted())
                self.assertEqual(report.path, placement.DispatchPathSettled())
                self.assertEqual(placement.retry_decision(self.assignment.destination, reason, 0, 2), placement.RetryAt(0))
                result = read_result(self.root / 'gpu-result', status, False)
                assert isinstance(result, UsableRunnerResult)
                self.assertEqual((result.word, result.reason), ('declined', 'busy'))

    def test_retains_capacity_when_cleanup_has_no_confirmation(self) -> None:
        status, stdout, _, report = self.run_fake_gpu('The GPU service ended', confirm_cleanup=False)
        self.assertEqual((status, stdout), (125, ''))
        self.assertEqual(report.outcome, placement.AttemptOutcomeUnavailable('The GPU service ended'))
        self.assertEqual(report.path, placement.DispatchPathPending('The GPU service ended'))

    def test_reconciled_termination_releases_the_retained_slot(self) -> None:
        from scripts.aws_target import cloud_gate
        from scripts.aws_target.controller_lock import control_lock

        self.configure_gate('# range: 1..600\ntermination_timeout_s=120\n'
            + f'credential_file={self.root / "credentials"}')
        destination = self.assignment.destination

        def retain_claim() -> placement.RetainedCleanupClaim:
            _ = self.run_fake_gpu('Unconfirmed termination', confirm_cleanup=False)
            claim = execution_identity.assigned_claim_id(self.assignment.episode, self.assignment.attempt)
            reference = placement.ProviderClaimReference('ssh', destination.target, destination.scope,
                claim, self.assignment.episode, self.assignment.attempt)
            return placement.RetainedCleanupClaim(reference, 'Hana GPU cleanup is pending')

        retained = retain_claim()
        claim = retained.reference.claim_id
        transport = target_config.read_execution_transport(target_config.configured_ssh_target(destination.target))
        from scripts.build_targets.execution_transport import HanaGpuNextestTransport
        assert isinstance(transport, HanaGpuNextestTransport)
        key = placement.HostEvidenceKey(destination, self.assignment.session, self.command, 'fixture',
            package=self.package, command_kind='test')
        constraints = placement.PlacementConstraints(self.assignment.source_key, self.command, str(self.root),
            self.package, self.assignment.session, (self.candidate(),), placement.PinnedHost(destination.target),
            command_kind='test')
        profile = records.StepProfile(self.package, 'nextest', 'source', records.ExpectedPeak(1024, 'fallback', 0))
        request = wire.PlacementRequest(self.assignment.episode, self.assignment.owner, 0, profile, constraints)
        book = ledger.CostLedger(self.account_dir)
        worker_lock = self.account_dir / 'gpu-size-trial'
        claim_lock = claim_state.state_paths(destination.target).lock
        running = ledger.GateRunning('i-fixture')
        budget = ledger.GateTrialBudget(claim, Decimal(2))
        booking = ledger.GateReservation('cloud-attempt', 10, 20, Decimal(1), Decimal(0),
            state=running, trial=budget,
            mode='gpu-size-trial', instance_type='g6.2xlarge', region='us-east-1')
        now = int(datetime.now(UTC).timestamp())
        pending = replace(booking, at=now, expires=now + 3600, cleanup=ledger.GateCleanupPending(
            ledger.GateCleanupTargets(booking.region, (running.instance_id,))))
        closed = replace(booking, state=ledger.GateTerminated(25, running.instance_id))
        other_trial = replace(closed, attempt='unrelated', trial=ledger.GateTrialBudget('another-trial', Decimal(2)))
        other_open = replace(other_trial, state=booking.state)
        expected_start = (tuple(cloud_gate.reconcile_command(self.account_dir, start_only=True)),
                          30, 'cloud-gate-reconcile')
        starts: list[tuple[tuple[str, ...], float, str]] = []

        def start(command: Sequence[str], timeout: float, *, existing_unit: str) -> None:
            self.assertIs(probe_existing_exclusive(claim_lock), LockAvailability.AVAILABLE)
            self.assertIs(probe_existing_exclusive(worker_lock / 'controller.lock'), LockAvailability.AVAILABLE)
            starts.append((tuple(command), timeout, existing_unit))
            if case in ('start fails', 'stderr closed'):
                raise OSError('fixture reconcile start failed')

        class ClosedStderr(StringIO):
            @override
            def write(self, text: str, /) -> int:
                del text
                raise BrokenPipeError('fixture stderr is closed')

        cases = (
            ('holder running', [booking], 0),
            ('worker locked', [other_trial, booking], 0),
            ('due', [other_trial, booking], 1),
            ('pending cleanup before expiry', [pending], 1),
            ('start fails', [booking], 2),
            ('closed while locked', [other_trial, closed], 0),
            ('closed', [other_trial, closed], 0),
            ('another trial closed', [other_trial], 0),
            ('another trial open', [other_open], 0),
            ('stderr closed', [booking], 2),
        )
        orphan_cases = ('another trial closed', 'another trial open')
        with control_lock(worker_lock):
            pass
        with (mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.trials),
                mock.patch.object(cloud_gate, 'start_reconcile_service', new=start)):
            for case, rows, start_count in cases:
                starts.clear()
                expected_claim = retained
                errors = StringIO()
                if case in (*orphan_cases, 'stderr closed'):
                    self.assignment = replace(self.assignment, attempt=case.replace(' ', '-'))
                    expected_claim = retain_claim()
                if case == 'stderr closed':
                    rows = [replace(booking, trial=replace(budget, trial_id=expected_claim.reference.claim_id))]
                    errors = ClosedStderr()
                with book.transaction() as state:
                    state.gate_reservations = rows
                holder = (process_start.Started(self.assignment.owner.start_time) if case == 'holder running'
                          else process_start.Gone())
                lock = control_lock(worker_lock) if case in ('worker locked', 'closed while locked') else nullcontext()
                with (self.subTest(case=case), lock, redirect_stderr(errors),
                        mock.patch.object(process_start, 'process_start', return_value=holder)):
                    evidence = adapter.read_gpu_evidence(transport, key, request)
                    if case in ('start fails', 'stderr closed'):
                        repeated = adapter.read_gpu_evidence(transport, key, request)
                        self.assertEqual(replace(repeated, observed_at=evidence.observed_at), evidence)
                    if case == 'start fails':
                        warning, = errors.getvalue().splitlines()
                        self.assertIn('fixture reconcile start failed', warning)
                    self.assertEqual(starts, [expected_start] * start_count)
                    if case in (*orphan_cases, 'closed'):
                        self.assertFalse(evidence.cleanup_claims)
                        self.assertEqual(evidence.eligibility, placement.AllowedHost())
                        self.assertFalse(adapter.gpu_claim_pending(destination.target, expected_claim.reference.claim_id))
                    else:
                        self.assertEqual(evidence.cleanup_claims, (expected_claim,))
                        self.assertEqual(evidence.eligibility, placement.TemporaryExclusion('busy'))

    def test_refused_service_start_releases_its_slot(self) -> None:
        from scripts.direct.runner_result import UsableRunnerResult, read_result

        for refuse_release, expected in (
            (False, placement.DispatchPathSettled()),
            (True, placement.DispatchPathPending(
                'The Hana GPU claim release remains pending: PermissionError: The fixture cannot remove the GPU claim')),
        ):
            with self.subTest(refuse_release=refuse_release):
                self.assignment = replace(self.assignment, attempt=f'refusal-{refuse_release}')
                status, stdout, stderr, report = self.run_fake_gpu(
                    'unused', refuse_start=True, refuse_release=refuse_release)
                self.assertEqual((status, stdout), (75, ''))
                reason = 'The Hana GPU service did not start (status 1)'
                self.assertIn(reason, stderr)
                self.assertEqual(report.outcome, execution_identity.HanaCommandAdmissionRefused(reason))
                self.assertEqual(report.evidence, execution_identity.ExecutionNotStarted())
                self.assertEqual(report.path, expected)
                result = read_result(self.root / 'gpu-result', status, False)
                assert isinstance(result, UsableRunnerResult)
                self.assertEqual((result.word, result.reason), ('hana_command_admission_refused', reason))
                if refuse_release:
                    mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope).unlink()

        _ = write_config_fixture(self.root / 'build_targets.conf', 'lanes.hana-gpu.hana=1\n')
        with self.subTest(case='unexpected error'):
            path = mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope)
            self.assignment = replace(self.assignment, attempt='unexpected-error')
            error = TypeError('fixture nextest error')
            with self.assertRaises(TypeError) as raised:
                _ = self.run_fake_gpu(error)
            self.assertIs(raised.exception, error)
            self.assertFalse(path.exists())

            self.assignment = replace(self.assignment, attempt='after-unexpected-error')
            status, _, _, report = self.run_fake_gpu(0)
            self.assertEqual(status, 0)
            self.assertEqual(report.path, placement.DispatchPathSettled())

        with (self.subTest(case='unexpected error with failed cleanup check'),
                mock.patch.object(gpu_trial_records, 'assigned_gpu_cleanup_confirmed',
                    side_effect=RecursionError('fixture cleanup check error')) as check_cleanup):
            self.assignment = replace(self.assignment, attempt='failed-cleanup-check')
            claim_id = placement.assigned_claim_reference(self.assignment).claim_id
            path = mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope)
            error = TypeError('fixture nextest error after service start')
            with self.assertRaises(TypeError) as raised:
                _ = self.run_fake_gpu(error, error_after_service=True, confirm_cleanup=False)
            self.assertIs(raised.exception, error)
            check_cleanup.assert_called_once_with(claim_id)
            self.assertTrue(path.is_file())
            self.assertTrue(adapter.gpu_claim_pending('hana-gpu', claim_id))
            path.unlink()

        with (self.subTest(case='completed step with failed cleanup check'),
                mock.patch.object(gpu_trial_records, 'assigned_gpu_cleanup_confirmed',
                    side_effect=RecursionError('fixture cleanup check error')) as check_cleanup):
            self.assignment = replace(self.assignment, attempt='completed-with-failed-cleanup-check')
            claim_id = placement.assigned_claim_reference(self.assignment).claim_id
            path = mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope)
            status, _, _, report = self.run_fake_gpu(0, confirm_cleanup=False)
            self.assertEqual(status, 0)
            check_cleanup.assert_called_once_with(claim_id)
            self.assertTrue(path.is_file())
            self.assertEqual(report.path, placement.DispatchPathPending(
                'The Hana GPU claim release remains pending: RecursionError: fixture cleanup check error'))

    def test_pending_claim_release_preserves_the_test_verdict_and_output(self) -> None:
        for refuse_release, reason in (
            (False, 'The Hana GPU claim release remains pending'),
            (True, 'The Hana GPU claim release remains pending: PermissionError: The fixture cannot remove the GPU claim'),
        ):
            with self.subTest(refuse_release=refuse_release):
                self.assignment = replace(self.assignment, attempt=f'pending-release-{refuse_release}')
                status, stdout, stderr, report = self.run_fake_gpu(100,
                    refuse_release=refuse_release, confirm_cleanup=refuse_release)
                self.assertEqual((status, stdout, stderr), (100, 'output\n', 'diagnostics\n'))
                self.assertEqual(report.outcome, placement.AttemptCompleted(100))
                self.assertEqual(report.path, placement.DispatchPathPending(reason))
                mac_test.claim_path(claim_state.state_paths('hana-gpu'), self.assignment.destination.scope).unlink()

    def test_queue_outage_preserves_the_test_verdict_and_output(self) -> None:
        status, stdout, stderr, report = self.run_fake_gpu(100, report_unavailable=True)
        self.assertEqual((status, stdout), (100, 'output\n'))
        self.assertEqual(stderr, 'diagnostics\nHana GPU queue report failed: fixture queue outage\n')
        self.assertEqual(report.outcome, placement.AttemptCompleted(100))


if __name__ == '__main__':
    _ = unittest.main()
