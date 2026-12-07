"""Test AWS CLI error codes and the prices that the AWS page shows."""
import ast
from collections.abc import Sequence
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.alerts import switch
from scripts.aws_target import aws_target, ledger, plan_identity, price_days, run_cost, spot_table
from scripts.aws_target.aws_cli import AwsUnavailable, aws_error_code
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.ledger_test_support import AwsSettingsFixture, CostFixture, account_fixture_path, instant, write_settled_bill
from scripts.build_targets import target_config
from scripts.buildlog import cli
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.fixture_conf_keys import python_key_reads



class ConfigNumberReaderTests(unittest.TestCase):
    def test_literal_numeric_readers_match_the_config_notes(self) -> None:
        root = Path(__file__).resolve().parents[2]
        paths = subprocess.check_output(
            ['git', 'ls-files', '-z', 'config/', 'scripts/'], cwd=root, text=True, timeout=TEST_HANG_GUARD_SECS)
        tracked = [Path(name) for name in paths.split('\0') if name]
        reader_notes = {'number': '# range:', 'whole': '# whole:'}
        notes: dict[str, dict[str, str]] = {}
        for path in tracked:
            if path.parent == Path('config') and path.suffix == '.conf':
                for key, setting in conf.settings((root / path).read_text(encoding='utf-8')).items():
                    note = setting.limit.partition(':')[0] + ':'
                    if note in reader_notes.values():
                        notes.setdefault(key, {})[path.name] = note

        # These readers get the config through a helper or a parameter.
        shared_keys = {
            ('scripts/build_queue/admission_service.py', 'free_floor_gib'): 'mac_test.conf',
            ('scripts/hana_instances/hana_instances.py', 'stop_grace_seconds'): 'hana_instances.conf',
            ('scripts/lib/nix_env.py', 'command_timeout_seconds'): 'nix_env.conf',
            ('scripts/lint/sweep.py', 'free_floor_gib'): 'mac_test.conf',
            ('scripts/mac_test/eligibility.py', 'free_floor_gib'): 'mac_test.conf',
            ('scripts/mac_test/offload.py', 'free_floor_gib'): 'mac_test.conf',
        }
        problems: list[str] = []
        for path in tracked:
            if (path.parts[0] != 'scripts' or path.suffix not in {'.py', ''}
                    or path.name.startswith('test_') or path.name.endswith(('_test_support.py', '_fixture.py'))
                    or {'fixtures', 'tests', 'testdata', 'test_data'}.intersection(path.parts)
                    or not (root / path).is_file()):
                continue
            content = (root / path).read_bytes()
            if not path.suffix and not re.match(rb'#![^\n]*\bpython[\d.]*\b', content):
                continue
            if not re.search(rb'\.\s*(?:number|whole)\b', content):
                continue
            resolved: dict[tuple[int, str], str] | None = None
            for node in ast.walk(ast.parse(content, filename=str(path))):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                expected = reader_notes.get(node.func.attr)
                if expected is None:
                    continue
                key = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == 'key'), None)
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value not in notes:
                    continue
                definitions = notes[key.value]
                if len(set(definitions.values())) > 1:
                    if resolved is None:
                        reads = python_key_reads(str(path), content, set(notes))
                        resolved = {(read.line, read.setting.key): read.setting.conf_name for read in reads.resolved}
                    file = resolved.get((key.lineno, key.value), shared_keys.get((str(path), key.value)))
                    if file is None:
                        problems.append(f'{path}:{node.lineno}: identify the config file for {key.value}')
                        continue
                    definitions = {file: definitions[file]} if file in definitions else {}
                for file, note in definitions.items():
                    if note != expected:
                        problems.append(f'{path}:{node.lineno}: {node.func.attr}({key.value!r}) expects {expected} '
                                        + f'config/{file} uses {note}')
        self.assertEqual(problems, [], '\n'.join(problems))


class AwsServeTests(unittest.TestCase):
    def test_serve_runs_one_tick_with_repository_settings(self) -> None:
        settings = Path(__file__).resolve().parents[2] / 'config' / 'aws_target.conf'
        values = conf.settings(settings.read_text(encoding='utf-8'))
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        pause = mock.Mock()
        keep_running = iter((True, False))

        with tempfile.TemporaryDirectory(prefix='aws-start-') as temporary:
            directory = Path(temporary)
            self.assertEqual(aws_target.serve(settings, directory, run=run, pause=pause,
                keep_running=keep_running.__next__, code_version=lambda: 'fixture-version'), 0)
            run.assert_called_once_with([sys.executable, str(settings.parents[1] / 'scripts/aws_target/aws_target.py'),
                'tick', '--settings', str(settings), '--directory', str(directory)],
                timeout=int(values['refresh_timeout_s'].value), check=False, text=True)
        pause.assert_called_once_with(int(values['refresh_interval_s'].value))


class DeploymentRevertTests(unittest.TestCase):
    def test_revert_selects_the_first_parent_only_for_merges(self) -> None:
        from scripts.production import merge_checkpoint as checkpoint

        checkout = Path('fixture')
        for parents, options in (('bad base', ()), ('bad base branch', ('--mainline', '1'))):
            with self.subTest(parents=parents):
                results = [subprocess.CompletedProcess([], 0, value, '') for value in (parents, '', 'reverted')]
                with mock.patch.object(checkpoint, 'git', side_effect=results) as git:
                    self.assertEqual(checkpoint.revert_head(checkout, 'bad'), 'reverted')
                git.assert_any_call(checkout, 'revert', '--no-edit', *options, 'bad')

    def test_admission_starts_once_and_blocks_if_still_unavailable(self) -> None:
        from scripts.production import checkpoint_gate, merge_checkpoint as checkpoint

        for initial, after in (('', ''), ('no socket', ''), ('no socket', 'startup failed')):
            with (self.subTest(initial=initial, after=after),
                  mock.patch.object(checkpoint, 'admission_start_error', side_effect=[initial, after]),
                  mock.patch.object(checkpoint, 'revert_service_command') as service):
                if after:
                    with self.assertRaisesRegex(checkpoint_gate.Stop, 'startup failed') as failure:
                        checkpoint.require_revert_admission()
                    self.assertEqual(failure.exception.state, 'blocked')
                else:
                    checkpoint.require_revert_admission()
                commands = [mock.call(action, *checkpoint.ADMISSION_UNITS) for action in ('reset-failed', 'start')]
                self.assertEqual(service.call_args_list, commands if initial else [])

    def test_revert_only_publishes_a_green_tip_on_the_tested_main(self) -> None:
        from scripts.lib import land_main, main_push_lock, main_sync
        from scripts.production import checkpoint_gate, merge_checkpoint as checkpoint
        from scripts.production.production_doc import Refusal

        main, candidate = Path('main'), Path('candidate')
        for stage in ('conflict', 'blocked', 'red', 'main moved', 'install failed', 'recovery failed', 'ok'):
            head_error = checkpoint_gate.Stop('revert', 'failed', 'conflict', '') if stage == 'conflict' else None
            block = checkpoint_gate.Stop('revert gate', 'blocked', 'admission', '') if stage == 'blocked' else None
            gate_error = Refusal('red gate') if stage == 'red' else None
            recovery_error = Refusal('no fresh tick') if stage == 'recovery failed' else None
            results = [subprocess.CompletedProcess([], 0, value, '') for value in ('', 'base', 'bad', '', 'reverted')]
            with (self.subTest(stage=stage), redirect_stdout(StringIO()),
                  mock.patch.object(checkpoint, 'git', side_effect=results),
                  mock.patch.object(land_main, 'exact_hook_checkout', return_value=nullcontext(candidate)),
                  mock.patch.object(checkpoint, 'revert_head', return_value='reverted', side_effect=head_error),
                  mock.patch.object(checkpoint, 'merge_paths', return_value=('config/aws_target.conf',)),
                  mock.patch.object(checkpoint, 'require_revert_admission', side_effect=block),
                  mock.patch.object(checkpoint, 'require_service_starts') as starts,
                  mock.patch.object(checkpoint, 'revert_gate', side_effect=gate_error) as gate,
                  mock.patch.object(main_push_lock, 'main_push_lock', return_value=nullcontext()),
                  mock.patch.object(land_main, 'remote_branch_commit', return_value='new' if stage == 'main moved' else 'base'),
                  mock.patch.object(checkpoint, 'require_live_files_clear'),
                  mock.patch.object(land_main, 'land', return_value=land_main.Landed(
                      'reverted', 'main', land_main.Pushed(), land_main.HookAbsent())) as land,
                  mock.patch.object(main_sync, 'sync', return_value=main_sync.Outcome(
                      'diverged' if stage == 'install failed' else main_sync.ADVANCED, 'test outcome')),
                  mock.patch.object(checkpoint, 'recover_reverted_services', side_effect=recovery_error) as recover):
                if stage == 'ok':
                    checkpoint.revert_on_main(main, 'bad', 'actor')
                else:
                    with self.assertRaises((Refusal, checkpoint_gate.Stop)):
                        checkpoint.revert_on_main(main, 'bad', 'actor')
                if stage in ('ok', 'recovery failed'):
                    recover.assert_called_once_with('reverted', ('config/aws_target.conf',), 'actor')
                else:
                    recover.assert_not_called()
                if stage in ('conflict', 'blocked', 'red', 'main moved'):
                    land.assert_not_called()
                else:
                    land.assert_called_once_with(candidate, 'reverted', retry_source=main)
                if stage in ('conflict', 'blocked'):
                    starts.assert_not_called()
                    gate.assert_not_called()
                else:
                    starts.assert_called_once_with(candidate, 'reverted')
                    gate.assert_called_once_with(candidate)

    def test_recovery_restarts_or_reloads_the_services_changed_by_the_revert(self) -> None:
        from scripts.build_queue import admission_client, admission_protocol
        from scripts.production import merge_checkpoint as checkpoint
        from scripts.production.production_doc import Refusal

        for path, aws, admission in (('config/aws_target.conf', True, False),
                                     ('config/build_admission.conf', False, True),
                                     ('config/build_targets.conf', True, True)):
            with (self.subTest(path=path),
                  mock.patch.object(checkpoint, 'revert_service_command') as service,
                  mock.patch.object(admission_client, 'reload_service', return_value=admission_protocol.Ok()) as reload,
                  mock.patch.object(checkpoint, 'wait_for_revert_health') as health):
                checkpoint.recover_reverted_services('reverted', (path,), 'actor')
                actions = [mock.call('--user', action, checkpoint.AWS_SERVICE)
                           for action in ('reset-failed', 'restart') if aws]
                if admission:
                    actions.append(mock.call('reset-failed', *checkpoint.ADMISSION_UNITS))
                self.assertEqual(service.call_args_list, actions)
                self.assertEqual(reload.call_count, int(admission))
                health.assert_called_once_with('reverted', mock.ANY, restarted_aws=aws)
                if admission and not aws:
                    health.reset_mock()
                    reload.return_value = admission_protocol.Refused('reload refused')
                    with self.assertRaisesRegex(Refusal, 'reload refused'):
                        checkpoint.recover_reverted_services('reverted', (path,), 'actor')
                    health.assert_not_called()

    def test_recovery_requires_a_fresh_tick_and_a_completed_admission_pass(self) -> None:
        from scripts.build_queue import queue_snapshot
        from scripts.lib import inotify
        from scripts.production import merge_checkpoint as checkpoint
        from scripts.production.production_doc import Refusal

        settings = Path(__file__).resolve().parents[2] / 'config/aws_target.conf'
        for stamp, revision, tick_error, written, reason in (
            (24.0, 'reverted', '', 24.0, ''),
            (24.0, 'reverted', 'tick failed', 24.0, 'tick failed'),
            (24.0, 'previous', '', 24.0, 'No fresh'),
            (22.0, 'reverted', '', 24.0, 'No fresh'),
            (24.0, 'reverted', '', 22.0, 'No fresh'),
        ):
            descriptor = os.open(os.devnull, os.O_RDONLY)
            with (self.subTest(stamp=stamp, revision=revision, tick_error=tick_error, written=written),
                  mock.patch.object(conf, 'read_or_repository', return_value=conf.read(settings)),
                  mock.patch.object(inotify, 'open_watch', return_value=descriptor),
                  mock.patch.object(inotify, 'add_watch'),
                  mock.patch('select.select', return_value=([], [], [])),
                  mock.patch.object(aws_target, 'read_tick_health', return_value={
                      'finished_at': stamp, 'commit': revision, 'failure': tick_error}),
                  mock.patch.object(queue_snapshot, 'read_queue_snapshot',
                                    return_value=mock.Mock(spec=queue_snapshot.QueueSnapshot, written_at=written)),
                  mock.patch.object(checkpoint, 'admission_start_error', return_value='')):
                if reason:
                    with self.assertRaisesRegex(Refusal, reason):
                        checkpoint.wait_for_revert_health('reverted', 23.0, restarted_aws=True)
                else:
                    checkpoint.wait_for_revert_health('reverted', 23.0, restarted_aws=True)


class AwsErrorCodeTests(unittest.TestCase):
    def test_aws_error_code_reads_named_service_code(self) -> None:
        error = AwsUnavailable('aws: [ERROR]: An error occurred (InvalidInstance.NotFound) '
                               + 'when calling the DescribeInstances operation: fixture')
        self.assertEqual(aws_error_code(error), 'InvalidInstance.NotFound')

    def test_aws_error_code_accepts_http_status_only_when_enabled(self) -> None:
        for status, expected in (('99', ''), ('100', '100'), ('404', '404'), ('599', '599'), ('600', '')):
            with self.subTest(status=status):
                error = AwsUnavailable(f'An error occurred ({status}) when calling the GetObject operation: fixture')
                self.assertEqual(aws_error_code(error), '')
                self.assertEqual(aws_error_code(error, allow_status=True), expected)
                self.assertEqual(aws_error_code(error, allow_status=True, first_attempt_of='GetObject'), '')

    def test_aws_error_code_requires_the_expected_operation(self) -> None:
        for code in ('AccessDenied', '403'):
            with self.subTest(code=code):
                error = AwsUnavailable(f'An error occurred ({code}) when calling the GetObject operation: fixture')
                self.assertEqual(aws_error_code(error, allow_status=True, operation='GetObject'), code)
                self.assertEqual(aws_error_code(error, allow_status=True, operation='ListObjectsV2'), '')

    def test_aws_error_code_requires_zero_retries_for_first_attempt(self) -> None:
        for retries, expected in (('', 'UnauthorizedOperation'), (' (reached max retries: 0)', 'UnauthorizedOperation'),
                                  (' (reached max retries: 1)', '')):
            with self.subTest(retries=retries):
                error = AwsUnavailable('An error occurred (UnauthorizedOperation) when calling the '
                                       + f'RunInstances operation{retries}: fixture')
                self.assertEqual(aws_error_code(error, operation='RunInstances'), 'UnauthorizedOperation')
                self.assertEqual(aws_error_code(error, first_attempt_of='RunInstances'), expected)
                self.assertEqual(aws_error_code(error, first_attempt_of='ExecuteChangeSet'), '')


class HanaGpuSnapshotTests(CostFixture):
    def test_snapshot_reads_and_displays_hana_gpu_prices(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-1\n'
                                  + 'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8')
        now = 1768478400
        reads: list[str] = []

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, timeout, check, env
            if 'describe-spot-price-history' in arguments:
                sizes = arguments[arguments.index('--instance-types') + 1:arguments.index('--product-descriptions')]
                reads.extend(sizes)
                return subprocess.CompletedProcess(arguments, 0, json.dumps({'SpotPriceHistory': [
                    {'InstanceType': size, 'AvailabilityZone': 'us-east-1a', 'SpotPrice': '0.52',
                     'Timestamp': datetime.fromtimestamp(now, UTC).isoformat()} for size in sizes]}), '')
            self.assertIn('get-service-quota', arguments)
            return subprocess.CompletedProcess(arguments, 0, '{"Quota":{"Value":8}}', '')

        with mock.patch.object(plan_identity, 'plan_credentials',
                               side_effect=plan_identity.PlanIdentityRefused('The AWS plan key is missing.')):
            status = aws_target.snapshot(self.settings, self.state, execute=execute, clock=lambda: now)
        self.assertEqual(status, 0)
        self.assertEqual(reads.count('g6.2xlarge'), 1)
        self.assertEqual(reads.count('g4dn.2xlarge'), 1)
        prices = ledger.read_spot_prices(self.state)
        self.assertEqual({price.usd_per_hour for price in prices if price.instance_type == 'g4dn.2xlarge'}, {Decimal('.52')})
        _, gpu = spot_table.spot_tables(self.state, now, conf.read_or_repository('cloud_gate'),
            settings_path=self.settings).prices
        self.assertEqual(gpu.rows[0][gpu.headers.index('g4dn.2xlarge')], '0.5200')


class BuildlogAwsSnapshotTests(AwsSettingsFixture):
    def test_buildlog_snapshot_accepts_auth_failure_and_reports_local_write_error(self) -> None:
        self.configure_gate('spot_candidate_regions=us-east-1')
        checkout_settings = self.root / 'aws_target.conf'
        auth_failure = ('aws: [ERROR]: An error occurred (AuthFailure) '
                        + 'when calling the DescribeSpotPriceHistory operation: fixture')

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, timeout, check, env
            self.assertIn('describe-spot-price-history', arguments)
            return subprocess.CompletedProcess(arguments, 255, '', auth_failure)

        read_prices = partial(aws_target.snapshot, execute=execute, clock=lambda: 1768478400)
        for local_error, expected in ((None, 0), (OSError('fixture disk error'), 1)):
            with self.subTest(local_error=local_error):
                directory = self.state / str(expected)
                with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
                      mock.patch.object(aws_target, 'snapshot', side_effect=read_prices),
                      mock.patch.object(aws_target, 'read_snapshot_quota_requests', return_value=()),
                      mock.patch.object(aws_target, 'hours_gap_notices', return_value=0) as hours,
                      mock.patch.object(aws_target, 'placement_snapshot') as placement,
                      mock.patch.object(price_days, 'record', side_effect=local_error),
                      redirect_stderr(StringIO()) as errors):
                    self.assertEqual(cli.aws_snapshot(), expected)
                self.assertIn('AWS not available', errors.getvalue())
                if local_error is not None:
                    self.assertIn('daily Spot prices not saved: OSError: fixture disk error', errors.getvalue())
                failure, = aws_target.snapshot_failures(aws_target.read_snapshot(directory))
                self.assertEqual(failure.error, 'AwsUnavailable')
                self.assertIn('AuthFailure', failure.reason)
                hours.assert_called_once_with(checkout_settings, directory)
                placement.assert_called_once_with(checkout_settings, directory)


class HoursGapPolicyTests(CostFixture):
    now: int = instant('2026-01-15T12:00:00Z')

    @override
    def setUp(self) -> None:
        super().setUp()
        self.configure('region=us-east-2\ncost_explorer_interval_seconds=1\n')
        self.configure_gate('machines=m7a.8xlarge cpu 32\n')
        end = instant('2026-01-15T00:00:00Z')
        book = ledger.CostLedger(self.state)
        with book.transaction():
            pass
        bill = ledger.ChargeRead('2026-01-14', end + 1, end - 86400, end, Decimal(1), Decimal(0), Decimal(0),
                                 (ledger.UsageTypeCost('USE2-SpotUsage:m7a.8xlarge', Decimal(1), Decimal(2), 'Hrs'),))
        write_settled_bill(self.state, bill, self.settings)
        account_home = self.root / 'account'
        account = account_fixture_path(account_home)
        account.parent.mkdir(parents=True)
        _ = account.write_bytes(self.settings.read_bytes())
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            'HOME': str(account_home), 'BUILD_TARGETS_STATE_DIR': str(self.state.parent),
        })))

    def test_unsettled_bill_sends_no_gap_notice(self) -> None:
        self.replace('cost_explorer_unchanged_reads', '3')
        with mock.patch.object(aws_target, 'send_hours_gap', return_value=True) as notice:
            self.assertEqual(aws_target.hours_gap_notices(self.settings, self.state, clock=lambda: self.now), 0)
            notice.assert_not_called()
            self.replace('cost_explorer_unchanged_reads', '2')
            self.assertEqual(aws_target.hours_gap_notices(self.settings, self.state, clock=lambda: self.now), 0)
            notice.assert_called_once()

    def test_a_notice_kept_for_the_next_batch_counts_as_sent(self) -> None:
        # List 2249: send.py keeps a message for bob's next batch; the hourly service failed and sent it again each hour.
        for header, code, accepted in (('SENT: delivered', 0, True), ('KEPT: saved for the next batch to bob', 0, True),
                                       ('QUEUED: queued for bob', 1, True), ('FAILED: no route', 3, False),
                                       ('HELD: waits for review', 4, False)):
            with self.subTest(header=header):
                answer = subprocess.CompletedProcess(['send.py'], code, header + '\n', '')
                with (mock.patch.object(switch, 'allowed', return_value=True),
                      mock.patch.object(subprocess, 'run', return_value=answer)):
                    self.assertEqual(aws_target.send_hours_gap('fixture notice', 5), accepted)

    def test_unreadable_settlement_policy_sends_no_gap_notice(self) -> None:
        self.remove('cost_explorer_unchanged_reads')
        errors = StringIO()
        with mock.patch.object(aws_target, 'send_hours_gap') as notice, redirect_stderr(errors):
            self.assertEqual(aws_target.hours_gap_notices(self.settings, self.state, clock=lambda: self.now), 0)
        notice.assert_not_called()
        self.assertIn('AWS bill settlement unavailable', errors.getvalue())
        self.assertIn('cost_explorer_unchanged_reads', errors.getvalue())


class HanaDiskCheckTests(CostFixture):
    """List 1041: AWS removed the Hana data disk without a down run, and the storage row stayed open."""

    now: int = 1768478400
    volume: str = 'vol-fixture'

    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.calls: list[tuple[str, ...]] = []
        self.answer: tuple[int, str, str] = (0, json.dumps({'Volumes': []}), '')

    @override
    def setUp(self) -> None:
        super().setUp()
        credentials = self.root / '.config/aws-build/credentials'
        credentials.parent.mkdir(parents=True)
        credentials.touch()
        (self.state / 'hana').mkdir()
        _ = (self.state / 'hana' / 'setup.json').write_text(
            json.dumps({'data_volume': self.volume, 'region': 'us-east-2'}))
        with ledger.CostLedger(self.state).transaction() as state:
            state.hana_storage = [ledger.HanaStorageExposure(self.now - 86400, Decimal('27'))]

    def execute(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check, env
        self.calls.append(tuple(arguments))
        code, stdout, stderr = self.answer
        return subprocess.CompletedProcess(arguments, code, stdout, stderr)

    def check(self) -> int:
        with redirect_stderr(StringIO()):
            return aws_target.hana_disk_check(self.settings, self.state, execute=self.execute, clock=lambda: self.now)

    def storage(self) -> list[ledger.HanaStorageExposure]:
        return ledger.CostLedger(self.state).read_snapshot().hana_storage

    def test_an_absent_disk_closes_the_open_storage_row(self) -> None:
        self.answer = (254, '', 'An error occurred (InvalidVolume.NotFound) when calling the DescribeVolumes '
                       + f"operation: The volume '{self.volume}' does not exist.")
        self.assertEqual(self.check(), 0)
        self.assertEqual([row.state for row in self.storage()], [ledger.HanaExposureClosed(self.now)])
        self.assertEqual(len(self.calls), 1)
        call = self.calls[0]
        self.assertEqual(call[call.index('--region') + 1], 'us-east-2')
        self.assertEqual(call[call.index('--volume-ids') + 1], self.volume)
        self.assertEqual(self.check(), 0)
        self.assertEqual(len(self.calls), 1)

    def test_an_empty_or_deleted_reply_closes_the_row(self) -> None:
        self.answer = (0, json.dumps({'Volumes': [{'VolumeId': self.volume, 'State': 'deleted'}]}), '')
        self.assertEqual(self.check(), 0)
        self.assertEqual([row.state for row in self.storage()], [ledger.HanaExposureClosed(self.now)])

    def test_a_present_disk_keeps_the_row_open(self) -> None:
        for state in ('available', 'in-use', 'deleting'):
            self.answer = (0, json.dumps({'Volumes': [{'VolumeId': self.volume, 'State': state}]}), '')
            self.assertEqual(self.check(), 0)
            self.assertEqual([row.state for row in self.storage()], [ledger.HanaExposureOpen()])

    def test_a_failed_read_keeps_the_row_open(self) -> None:
        self.answer = (254, '', 'An error occurred (UnauthorizedOperation) when calling the DescribeVolumes operation')
        with self.assertRaises(AwsUnavailable):
            _ = self.check()
        self.assertEqual([row.state for row in self.storage()], [ledger.HanaExposureOpen()])

    def test_an_open_compute_row_makes_no_call(self) -> None:
        with ledger.CostLedger(self.state).transaction() as state:
            state.hana_compute = [ledger.HanaComputeExposure(self.now - 600, self.now + 600, 1, Decimal('.2'),
                                                             region='us-east-2')]
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.calls, [])

    def test_no_saved_disk_makes_no_call(self) -> None:
        _ = (self.state / 'hana' / 'setup.json').write_text(json.dumps({'region': 'us-east-2'}))
        self.assertEqual(self.check(), 0)
        (self.state / 'hana' / 'setup.json').unlink()
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual([row.state for row in self.storage()], [ledger.HanaExposureOpen()])

    def test_hourly_runs_the_check_after_a_failed_price_read(self) -> None:
        with (mock.patch.object(aws_target, 'snapshot', side_effect=OSError('price fixture')),
              mock.patch.object(aws_target, 'hours_gap_notices', return_value=0),
              mock.patch.object(aws_target, 'placement_snapshot'),
              mock.patch.object(aws_target, 'hana_disk_check', return_value=0) as check,
              redirect_stderr(StringIO())):
            self.assertEqual(aws_target.hourly(self.settings, self.state), 1)
        check.assert_called_once_with(self.settings, self.state)


class SpotPlacementTests(CostFixture):
    now: int = 1768478400
    regions: tuple[str, ...] = tuple(f'fixture-region-{index}' for index in range(19))
    types: tuple[str, ...] = ('c7a.4xlarge', 'c7a.8xlarge', 'm7a.4xlarge', 'm7a.8xlarge')

    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.credential_file: Path = Path()
        self.calls: list[tuple[str, ...]] = []
        self.refuse_zonal: bool = False

    @override
    def setUp(self) -> None:
        super().setUp()
        self.configure_gate('regions=' + ' '.join(self.regions) + '\nmachines='
                                 + machine_entries(self.types))
        self.credential_file = self.root / '.config/aws-build/credentials'
        self.credential_file.parent.mkdir(parents=True)
        self.credential_file.touch()

    def execute(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check
        assert env is not None
        self.assertEqual(env['AWS_SHARED_CREDENTIALS_FILE'], str(self.credential_file))
        self.assertEqual(env['AWS_MAX_ATTEMPTS'], '1')
        self.assertNotIn('AWS_ACCESS_KEY_ID', env)
        self.assertIn('get-spot-placement-scores', arguments)
        self.assertEqual(arguments[arguments.index('--target-capacity-unit-type') + 1], 'units')
        self.calls.append(tuple(arguments))
        zonal = '--single-availability-zone' in arguments
        region = arguments[arguments.index('--region-names') + 1]
        if zonal and self.refuse_zonal and region == self.regions[0]:
            return subprocess.CompletedProcess(arguments, 255, '', 'An error occurred (MaxConfigLimitExceededException) '
                                               + 'when calling the GetSpotPlacementScores operation: fixture')
        score: dict[str, object] = {'Region': region, 'Score': 7}
        if zonal:
            score['AvailabilityZoneId'] = 'fixture-az1'
        return subprocess.CompletedProcess(arguments, 0, json.dumps({'SpotPlacementScores': [score]}), '')

    def collect_at(self, now: int) -> None:
        with mock.patch.dict(os.environ, {'AWS_ACCESS_KEY_ID': 'fixture-other-key', 'AWS_MAX_ATTEMPTS': '5'}):
            aws_target.placement_snapshot(self.settings, self.state, execute=self.execute, clock=lambda: now)

    def test_collection_prioritizes_shapes_and_adds_one_accepted_shape_per_hour(self) -> None:
        regional, zonal = ledger.SpotPlacementScope.REGION, ledger.SpotPlacementScope.ZONE
        pair, all_types = ledger.SpotPlacementTypeSet.GATE_32_VCPU, ledger.SpotPlacementTypeSet.ALL_GATE_TYPES
        gate_32_vcpu = ('c7a.8xlarge', 'm7a.8xlarge')
        shapes = (
            (regional, pair, 8, gate_32_vcpu),
            (regional, all_types, 8, self.types),
            (zonal, pair, 8, gate_32_vcpu),
            (zonal, all_types, 8, self.types),
            (regional, all_types, 20, self.types),
        )
        expected = tuple(ledger.SpotPlacementRequest(scope, type_set, boxes, types, batch)
                         for scope, type_set, boxes, types in shapes for batch in (self.regions[:10], self.regions[10:]))
        self.assertEqual(aws_target.spot_placement_requests(conf.read_or_repository('cloud_gate')), expected)
        request_fields = [(request.boxes, request.scope is zonal, request.instance_types, request.regions)
                          for request in expected]
        for hour in range(168):
            with self.subTest(hour=hour):
                self.calls.clear()
                self.collect_at(self.now + 3600 * hour)
                facts: list[tuple[int, bool, tuple[str, ...], tuple[str, ...]]] = []
                for call in self.calls:
                    types = call[call.index('--instance-types') + 1:call.index('--target-capacity')]
                    regions = call[call.index('--region-names') + 1:call.index('--output')]
                    facts.append((int(call[call.index('--target-capacity') + 1]),
                                  '--single-availability-zone' in call, types, regions))
                self.assertEqual(facts, request_fields[:4 + 2 * hour])

    def test_configuration_limit_counts_recent_failed_bodies_and_leaves_batches_together(self) -> None:
        first = self.now - 24 * 3600
        requests = aws_target.spot_placement_requests(conf.read_or_repository('cloud_gate'))
        history = tuple(ledger.SpotPlacementSample(request, self.now - 3600, ()) for request in requests[:4])
        failures = (ledger.SpotPlacementFailure(replace(requests[0], boxes=1), first + 2, 'refused'),
                    *(ledger.SpotPlacementFailure(replace(requests[0], boxes=boxes), first + 3600 + boxes, 'refused')
                      for boxes in range(2, 7)))
        ledger.write_spot_placement_scores(self.state, (*history, *failures), self.now)

        self.collect_at(self.now + 1)
        self.assertEqual(len(self.calls), 4)

        # One expired body leaves one slot. The next shape needs two slots.
        self.calls.clear()
        self.collect_at(self.now + 3601)
        self.assertEqual(len(self.calls), 4)

        self.calls.clear()
        self.collect_at(self.now + 7200)
        self.assertEqual(len(self.calls), 6)
        self.assertTrue(all('--single-availability-zone' in call for call in self.calls[-2:]))

    def test_refusals_pause_growth_until_the_next_hour_and_keep_partial_scores(self) -> None:
        self.collect_at(self.now)
        self.refuse_zonal = True
        self.collect_at(self.now + 3600)
        self.collect_at(self.now + 3601)
        self.assertEqual(len(self.calls), 10)
        *samples, failed, second = ledger.read_spot_placement_scores(self.state)
        self.assertEqual(len(samples), 8)
        self.assertTrue(all(isinstance(row, ledger.SpotPlacementSample) and len(row.scores) == 1 for row in samples))
        assert isinstance(failed, ledger.SpotPlacementFailure)
        self.assertEqual(failed.reason, 'MaxConfigLimitExceededException')
        self.assertEqual(failed.request.scope, ledger.SpotPlacementScope.ZONE)
        self.assertEqual(failed.request.regions, self.regions[:10])
        assert isinstance(second, ledger.SpotPlacementSample)
        self.assertEqual(second.request.regions, self.regions[10:])
        self.assertEqual(len(second.scores), 1)
        self.collect_at(self.now + 7200)
        self.assertEqual(self.calls[-2:], self.calls[-8:-6])
        self.assertEqual(len(self.calls), 16)
        self.refuse_zonal = False
        self.collect_at(self.now + 10800)
        self.assertEqual(len(self.calls), 22)
        recovered = ledger.read_spot_placement_scores(self.state)[-2]
        assert isinstance(recovered, ledger.SpotPlacementSample)
        self.assertEqual(recovered.scores, (ledger.SpotPlacementScore(
            ledger.SpotPlacementZone(self.regions[0], 'fixture-az1'), 7),))
        self.collect_at(self.now + 14400)
        self.assertEqual(len(self.calls), 30)

    def test_collection_replaces_unreadable_history(self) -> None:
        _ = (self.state / ledger.SPOT_PLACEMENT_FILE).write_text('{')
        errors = StringIO()
        with redirect_stderr(errors):
            self.collect_at(self.now)
        self.assertEqual(errors.getvalue().splitlines(), ['aws_target: Spot placement history unreadable: JSONDecodeError'])
        self.assertEqual(len(self.calls), 4)
        saved = ledger.read_spot_placement_scores(self.state)
        self.assertEqual(len(saved), 4)
        self.assertTrue(all(isinstance(row, ledger.SpotPlacementSample) for row in saved))

    def test_hourly_collects_placement_when_the_hours_gap_file_is_unreadable(self) -> None:
        _ = (self.state / 'hours-gap-notices.json').write_text('{')
        collect = partial(aws_target.placement_snapshot, execute=self.execute, clock=lambda: self.now)
        with (mock.patch.object(aws_target, 'snapshot', return_value=0) as prices,
              mock.patch.object(run_cost, 'day_hours_checks', return_value={}),
              mock.patch.object(aws_target, 'placement_snapshot', side_effect=collect),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(aws_target.hourly(self.settings, self.state), 1)
        prices.assert_called_once_with(self.settings, self.state)
        self.assertIn('hours-gap check failed: JSONDecodeError', errors.getvalue())
        self.assertEqual(len(self.calls), 4)

    def test_hourly_checks_hours_and_placement_when_the_price_snapshot_raises(self) -> None:
        with (mock.patch.object(aws_target, 'snapshot', side_effect=OSError('price fixture')),
              mock.patch.object(aws_target, 'hours_gap_notices', return_value=2) as hours,
              mock.patch.object(aws_target, 'placement_snapshot', side_effect=OSError('placement fixture')) as placement,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(aws_target.hourly(self.settings, self.state), 2)
        hours.assert_called_once_with(self.settings, self.state)
        placement.assert_called_once_with(self.settings, self.state)
        self.assertIn('price snapshot failed: OSError', errors.getvalue())
        self.assertIn('placement snapshot failed: OSError', errors.getvalue())


class AccountChargeReadTests(unittest.TestCase):
    def test_a_usage_group_with_an_empty_quantity_unit_is_read(self) -> None:
        """The 2026-11-30 outage: one Cost Explorer group had an empty UsageQuantity Unit, and no gate launched."""
        groups = [{'Keys': ['USE2-SpotUsage:m7a.8xlarge'], 'Metrics': {
                       'UnblendedCost': {'Amount': '1.5', 'Unit': 'USD'}, 'UsageQuantity': {'Amount': '3', 'Unit': 'Hrs'}}},
                  {'Keys': ['USE2-DataTransfer-Out-Bytes'], 'Metrics': {
                       'UnblendedCost': {'Amount': '0', 'Unit': 'USD'}, 'UsageQuantity': {'Amount': '0', 'Unit': ''}}},
                  {'Keys': ['USE2-Requests-Tier1'], 'Metrics': {
                       'UnblendedCost': {'Amount': '0', 'Unit': 'USD'}, 'UsageQuantity': {'Amount': '0'}}}]
        reply = {'ResultsByTime': [{'TimePeriod': {'Start': '2026-11-30', 'End': '2026-12-01'},
                                    'Estimated': True, 'Groups': groups}]}

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, timeout, check, env
            self.assertIn('get-cost-and-usage', arguments)
            return subprocess.CompletedProcess(list(arguments), 0, json.dumps(reply), '')

        api = aws_target.AwsCli('fixture', 'us-east-1', 5.0, execute)
        readings = aws_target.fetch_account_charges(api, instant('2026-11-30T00:00:00Z'), instant('2026-12-01T00:00:00Z'),
                                                    instant('2026-11-30T12:00:00Z'), Decimal('0.01'))

        self.assertEqual([(row.usage_type, row.usd, row.quantity, row.unit) for row in readings[0].usage_types],
                         [('USE2-DataTransfer-Out-Bytes', Decimal(0), Decimal(0), ''),
                          ('USE2-Requests-Tier1', Decimal(0), Decimal(0), ''),
                          ('USE2-SpotUsage:m7a.8xlarge', Decimal('1.5'), Decimal(3), 'Hrs')])

    def test_a_read_that_fails_after_a_paid_page_carries_the_page_fee(self) -> None:
        """List 947: a failed read still costs its answered pages, so the ledger can count the fee."""
        groups = [{'Keys': ['USE2-SpotUsage:m7a.8xlarge'],
                   'Metrics': {'UnblendedCost': {'Amount': '1.5', 'Unit': 'EUR'},
                               'UsageQuantity': {'Amount': '3', 'Unit': 'Hrs'}}}]
        reply = {'ResultsByTime': [{'TimePeriod': {'Start': '2026-11-30', 'End': '2026-12-01'}, 'Estimated': True,
                                    'Groups': groups}]}

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, timeout, check, env
            return subprocess.CompletedProcess(list(arguments), 0, json.dumps(reply), '')
        api = aws_target.AwsCli('fixture', 'us-east-1', 5.0, execute)
        with self.assertRaises(ledger.ChargeReadError) as raised:
            _ = aws_target.fetch_account_charges(api, instant('2026-11-30T00:00:00Z'), instant('2026-12-01T00:00:00Z'),
                                                 instant('2026-11-30T12:00:00Z'), Decimal('0.01'))
        self.assertEqual((str(raised.exception), raised.exception.query_usd), ('Cost Explorer requires USD', Decimal('0.01')))


class TurnOnPriceReadTests(CostFixture):
    """L959: the hourly read skips while AWS is off, so the tick reads Spot quotas once when none is current."""
    now: int = 1768478400
    reads: list[str] = []
    starts: list[tuple[Path, Path]] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        self.configure_gate('spot_candidate_regions=us-east-1')
        self.reads = []
        self.starts = []
        _ = self.enterContext(mock.patch.object(plan_identity, 'plan_credentials',
                                                side_effect=plan_identity.PlanIdentityRefused('The AWS plan key is missing.')))
        _ = self.enterContext(mock.patch.object(aws_target.AccountRefresh, 'refresh_charges'))

    def refuse(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
               check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check, env
        self.reads.append(arguments[1])
        raise AwsUnavailable('aws: [ERROR]: An error occurred (RequestLimitExceeded) when calling the fixture operation')

    def tick(self) -> None:
        aws_target.AccountRefresh(self.settings, self.state, clock=lambda: float(self.now),
                                  start_read=lambda settings, directory: self.starts.append((settings, directory))).tick()

    def read(self) -> int:
        with redirect_stderr(StringIO()):
            return aws_target.snapshot(self.settings, self.state, execute=self.refuse, clock=lambda: self.now,
                                       notify=lambda _key, _push, _timeout: True, allow_aws_unavailable=True)

    def test_the_tick_starts_one_read_when_no_quota_row_is_current(self) -> None:
        self.tick()
        self.assertEqual(self.starts, [(self.settings, self.state)])

    def test_the_tick_refreshes_the_account_with_only_hana_gpu_on(self) -> None:
        self.configure_targets('enabled.claude-aws=off\nenabled.hana-aws=off\nenabled.hana-gpu=on')
        with mock.patch.object(aws_target.AccountRefresh, 'refresh_charges') as charges:
            self.tick()
        self.assertEqual(self.starts, [(self.settings, self.state)])
        charges.assert_called_once()

    def test_the_tick_starts_no_read_while_a_quota_row_is_current(self) -> None:
        _ = (self.state / 'spot-prices.json').write_text(json.dumps({'prices': [], 'regions': [
            {'region': 'us-east-1', 'read_at': self.now - 60, 'standard_vcpus': '256', 'gpu_vcpus': '8'}]}))
        self.tick()
        self.assertEqual(self.starts, [])

    def test_a_failed_read_does_not_repeat_before_the_next_hourly_read(self) -> None:
        self.assertEqual(self.read(), 0)
        self.assertTrue(self.reads)
        first = len(self.reads)
        self.now += 60
        self.tick()
        self.assertEqual(self.read(), 0)
        self.assertEqual((self.starts, len(self.reads)), ([], first))
        self.now += conf.read(self.settings).whole('price_refresh_seconds')
        self.tick()
        self.assertEqual(self.starts, [(self.settings, self.state)])

    def test_a_read_that_stops_before_its_end_does_not_repeat_within_the_hour(self) -> None:
        with mock.patch.object(aws_target, 'write_text_atomic', side_effect=OSError('disk fixture')), \
             self.assertRaises(OSError):
            _ = self.read()
        first = len(self.reads)
        self.now += 60
        self.tick()
        self.assertEqual(self.read(), 0)
        self.assertEqual((self.starts, len(self.reads)), ([], first))
