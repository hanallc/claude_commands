"""Test AWS CLI error codes and the prices that the AWS page shows."""
import ast
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
import fcntl
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import re
from shutil import copy2
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace
from typing import cast, override
import unittest
from unittest import mock

from scripts.alerts import active, switch
from scripts.aws_target import (aws_target, aws_trial, cloud_gate, deploy, key_refusal, ledger, plan_identity, price_days,
                                quota_requests, run_cost, spot_table)
from scripts.aws_target.aws_cli import AwsUnavailable, aws_error_code
from scripts.aws_target.controller_lock import LEDGER_MIGRATION_PENDING, LedgerWriterFenced, ledger_writer
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.ledger_test_support import (
    AwsSettingsFixture, CostFixture, account_fixture_path, git_only, instant, write_settled_bill,
)
from scripts.build_targets import target_config
from scripts.buildlog import cli
from scripts.lib import atomic_file, conf
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import fixture_conf_keys, staff
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.lib.source_scan_test_support import parse_module, repository_scan
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.fixture_conf_keys import python_key_reads


WRITER_FILES = (
    'aws_target.py', 'aws_trial.py', 'cloud_gate.py', 'controller_lock.py', 'deploy.py',
    'gate_dispatch.py', 'gpu_size_trial.py', 'ledger.py', 'measurement.py', 'teardown.py',
)
_writer_trees: dict[tuple[str, str | bytes], ast.Module] = {}


def setUpModule() -> None:
    unittest.addModuleCleanup(_writer_trees.clear)


def source_tree(source: str | bytes, filename: str) -> ast.Module:
    """Reuse the installed writers across fixtures. Other files need only the current parse."""
    path = Path(filename)
    if path.name not in WRITER_FILES or path.parent.name != 'aws_target':
        return parse_module(source, filename)
    # The config scan reads bytes. The protocol check reads text from each installed copy.
    # Keep bytes separate if an encoding declaration can change their meaning.
    key = source
    if (isinstance(source, str) and not source.startswith('\ufeff')
            and not any('coding' in line for line in source.split('\n', 2)[:2])):
        key = source.encode('utf-8')
    identity = (path.name, key)
    if identity not in _writer_trees:
        _writer_trees[identity] = parse_module(source, filename)
    return _writer_trees[identity]


def scan_parse(source: str | bytes, filename: str = '<unknown>', mode: str = 'exec') -> ast.AST:
    if mode == 'exec':
        return source_tree(source, filename)
    return ast.parse(source, filename, mode)


# Replace only the two readers' local ast bindings. Annotation expressions still use the normal parser.
SCAN_AST = SimpleNamespace(**{**vars(ast), 'parse': scan_parse})


class GateLockReportTests(CostFixture):
    def test_cli_reports_median_and_p90_from_the_requested_hours(self) -> None:
        now = 100_000
        field = ledger.GATE_COST_LEDGER_LOCKS_FIELD
        rows: list[dict[str, object]] = [
            {'time': now - 7200, field: [{'step': 'prepare_gate_booking', 'wait_s': 100, 'hold_s': 100}]}]
        rows.extend(
            {'time': now - 1800, field: [{'step': 'prepare_gate_booking', 'wait_s': number, 'hold_s': number * 2}]}
            for number in range(1, 11))
        rows.extend((
            {'time': now, field: [{'step': 'prepare_gate_launch', 'wait_s': 0, 'hold_s': 0.5},
                                  {'step': 'prepare_gate_launch', 'wait_s': 'nan', 'hold_s': 1}]},
            {'time': now + 1, field: [{'step': 'prepare_gate_launch', 'wait_s': 100, 'hold_s': 100}]},
            {'time': now - 1, field: [{'step': 'reserve_gate', 'wait_s': 1, 'hold_s': 2}]},
            {'time': now - 1, 'local_steps': [{'name': 'gate_owner'}]},
        ))
        journal = ledger.CostLedger(self.state).launch_history_path
        _ = journal.write_text(''.join(json.dumps(row) + '\n' for row in rows) + '{incomplete')
        args = ['aws_target.py', 'gate-lock-timings', '--directory', str(self.state), '--hours', '0.5']
        with (mock.patch.object(sys, 'argv', args), mock.patch.object(aws_target, 'time', SimpleNamespace(time=lambda: now)),
              mock.patch.object(subprocess, 'run', side_effect=AssertionError('No external command')),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(aws_target.main(), 0)
        header, booking, launch, old_reserve = output.getvalue().splitlines()
        self.assertIn('Wait p90 (s)', header)
        self.assertIn('Hold median (s)', header)
        self.assertEqual(booking.split(), ['prepare_gate_booking', '10', '5.500000', '9.000000', '11.000000', '18.000000'])
        self.assertEqual(launch.split(), ['prepare_gate_launch', '1', '0.000000', '0.000000', '0.500000', '0.500000'])
        self.assertEqual(old_reserve.split(), ['reserve_gate', '1', '1.000000', '1.000000', '2.000000', '2.000000'])

    def test_cli_reports_an_empty_window(self) -> None:
        args = ['aws_target.py', 'gate-lock-timings', '--directory', str(self.state)]
        with mock.patch.object(sys, 'argv', args), redirect_stdout(StringIO()) as output:
            self.assertEqual(aws_target.main(), 0)
        self.assertEqual(output.getvalue(), 'No cost-ledger lock samples in the last 24 hours.\n')


class LedgerMigrationTests(CostFixture):
    def test_migration_dry_run_compares_the_copy_and_reports_installed_writers(self) -> None:
        now = instant('2026-01-31T23:59:30+00:00')
        self.text_setting('accounting_zone', 'UTC')
        book = ledger.CostLedger(self.state)
        book.observe(ledger.InstanceObservation(now - 1, 'terminated', 'fixture'))
        book.record_inventory(ledger.ResourceInventory(
            now - 1, (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        pending = ledger.GateReservation('pending', now, now + 120, Decimal('0.1'), Decimal('0.01'),
            region='us-east-2', instance_type='m7a.4xlarge', mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('fixture-trial', Decimal(10)))
        with book.transaction() as state:
            state.gate_reservations.extend((pending, replace(pending, attempt='ended', at=now - 120,
                                                           trial=ledger.GateTrialBudget('ended-trial', Decimal(5)),
                                                           state=ledger.GateTerminated(now - 60, 'i-ended'))))
        installed = self.root / '.claude/scripts/aws_target/aws_target.py'
        installed.parent.mkdir(parents=True)
        installed.touch()
        previous = {path.name: path.read_bytes() for path in self.state.iterdir()}
        args = ['aws_target.py', 'migrate-ledger', '--directory', str(self.state), '--settings', str(self.settings)]
        with (mock.patch.object(sys, 'argv', args), mock.patch('scripts.aws_target.aws_target.time.time', return_value=now),
              mock.patch.object(subprocess, 'run', side_effect=AssertionError('No external command')),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(aws_target.main(), 0)

        report = ledger.mapping(cast(object, json.loads(output.getvalue())))
        self.assertEqual(report['bookings'], 2)
        self.assertEqual(report['open_bookings'], 1)
        self.assertTrue(all(ledger.mapping(report['matches']).values()))
        self.assertIn('fixture-trial', ledger.mapping(ledger.mapping(report['version_3_totals'])['trials']))
        self.assertEqual(report['version_2_totals'], report['version_3_totals'])
        self.assertEqual(set(ledger.mapping(report['version_3_all_trial_totals'])), {'fixture-trial', 'ended-trial'})
        self.assertEqual(set(ledger.mapping(report['admission'])), {'ordinary', 'exempt', 'day_boundary', 'month_boundary'})
        self.assertEqual(set(ledger.mapping(report['installed_writers_without_version_3'])), {str(installed)})
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, previous)

    def test_dry_run_refuses_scratch_inside_the_source_or_live_folder_before_writing(self) -> None:
        live = self.root / 'targets' / 'aws'
        live.mkdir(parents=True)
        alias = self.root / 'scratch-alias'
        alias.symlink_to(live, target_is_directory=True)
        book = ledger.CostLedger(self.state)
        gate_settings = conf.read_or_repository('cloud_gate')
        now = instant('2026-01-31T23:59:30+00:00')
        for parent in (self.state, live, alias):
            with (self.subTest(parent=parent),
                  mock.patch.dict(os.environ, {'TMPDIR': str(parent), 'BUILD_TARGETS_STATE_DIR': str(live.parent)}),
                  mock.patch.object(Path, 'mkdir') as mkdir,
                  self.assertRaisesRegex(ledger.LedgerUnavailable, 'overlaps the source or live ledger')):
                _ = book.gate_start_migration_report(self.settings, gate_settings, now)
            mkdir.assert_not_called()

    def test_dry_run_releases_an_unused_copy_reserve_after_its_worker_exits(self) -> None:
        now = instant('2026-01-15T12:00:00+00:00')
        self.text_setting('accounting_zone', 'UTC')
        book = ledger.CostLedger(self.state)
        book.observe(ledger.InstanceObservation(now - 1, 'terminated', 'fixture'))
        book.record_inventory(ledger.ResourceInventory(
            now - 1, (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        trial = ledger.GateTrialBudget('copy-trial', Decimal(50))
        transfer = ledger.GpuClosureCopy('copy', trial, 'bucket', 'key',
            ledger.GpuBundleTransfer(100, Decimal(21)), now - 1, COUNTED_IN_DAILY_LIMIT)
        with book.transaction() as state:
            state.gpu_closure_copies.append(transfer)
        previous = book.path.read_bytes()
        controller = self.state / 'gpu-size-trial' / 'uploads' / 'controller.lock'
        controller.parent.mkdir(parents=True)
        gate_settings = conf.read_or_repository('cloud_gate')

        with exclusive(controller):
            active, active_matches = book.gate_start_migration_report(self.settings, gate_settings, now)
        abandoned, abandoned_matches = book.gate_start_migration_report(self.settings, gate_settings, now)

        self.assertTrue(active_matches)
        self.assertTrue(abandoned_matches)
        for version in ('version_2', 'version_3'):
            self.assertIn(trial.trial_id, ledger.mapping(active[version + '_all_trial_totals']))
            self.assertEqual(ledger.mapping(abandoned[version + '_all_trial_totals']), {})
            self.assertEqual(ledger.mapping(ledger.mapping(active['admission'])['ordinary'])[version], 'daily_limit')
            self.assertEqual(ledger.mapping(ledger.mapping(abandoned['admission'])['ordinary'])[version], 'allowed')
        self.assertEqual(book.path.read_bytes(), previous)

    def apply_fixture(self) -> tuple[ledger.CostLedger, int]:
        now = instant('2026-01-15T12:00:00+00:00')
        self.text_setting('accounting_zone', 'UTC')
        book = ledger.CostLedger(self.state)
        book.observe(ledger.InstanceObservation(now - 1, 'terminated', 'fixture'))
        book.record_inventory(ledger.ResourceInventory(
            now - 1, (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        installed = self.root / '.claude/scripts/aws_target'
        installed.mkdir(parents=True)
        for name in WRITER_FILES:
            _ = copy2(Path(__file__).with_name(name), installed)
        _ = self.enterContext(mock.patch.object(aws_target, 'ast', SCAN_AST))
        return book, now

    def test_writer_parse_tracks_replacements_at_the_same_path(self) -> None:
        path = self.root / 'replacement' / 'aws_target' / 'measurement.py'
        path.parent.mkdir(parents=True)
        _ = path.write_text('version = 1', encoding='utf-8')
        first = source_tree(path.read_bytes(), str(path))
        self.assertIs(source_tree(path.read_text(), str(path)), first)
        _ = path.write_text('version = 2', encoding='utf-8')
        changed = source_tree(path.read_text(), str(path))
        self.assertEqual(ast.unparse(changed), 'version = 2')
        self.assertIsNot(changed, first)

    def test_apply_refuses_an_old_installed_writer_before_fencing(self) -> None:
        book, now = self.apply_fixture()
        old = self.root / '.claude/scripts/aws_target/measurement.py'
        _ = old.write_text('LEDGER_WRITER_PROTOCOL = 2\n')
        before = book.path.read_bytes()
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(aws_target.report_ledger_migration(self.state, self.settings, now, apply=True), 1)
        self.assertIn(str(old), errors.getvalue())
        self.assertEqual(book.path.read_bytes(), before)
        self.assertFalse((self.state / LEDGER_MIGRATION_PENDING).exists())

    def test_apply_verifies_restore_and_publishes_history_before_json(self) -> None:
        book, now = self.apply_fixture()
        ledger.write_spot_prices(self.state, ())
        reading = ledger.ChargeRead('2026-01-14', now, now - 129600, now - 43200, Decimal(0), Decimal(0), Decimal(0))
        charges = self.state / 'charges'
        charges.mkdir()
        _ = (charges / '2026-01-14.json').write_text(json.dumps(ledger.charge_record(reading)))
        expected = book.read_snapshot()
        before = book.path.read_bytes()
        published: list[str] = []
        rename = os.replace

        def record_publication(source: str | Path, target: str | Path) -> None:
            path = Path(target)
            if path in (book.path, self.state / ledger.GATE_BOOKING_HISTORY_NAME):
                self.assertEqual(book.path.read_bytes(), before)
                self.assertTrue((self.state / LEDGER_MIGRATION_PENDING).is_file())
                published.append(path.name)
            rename(source, target)

        args = ['aws_target.py', 'migrate-ledger', '--apply', '--directory', str(self.state), '--settings', str(self.settings)]
        with (mock.patch.object(sys, 'argv', args), mock.patch.object(time, 'time', return_value=now),
              mock.patch.object(os, 'replace', side_effect=record_publication),
              mock.patch.object(subprocess, 'run', side_effect=AssertionError('No external command')),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(aws_target.main(), 0)
        report = ledger.mapping(cast(object, json.loads(output.getvalue())))
        self.assertEqual(report['installed_writers_without_version_3'], {})
        self.assertEqual(published, [ledger.GATE_BOOKING_HISTORY_NAME, book.path.name])
        self.assertEqual(book.read_snapshot(), expected)
        backup = Path(ledger.text(report, 'backup'))
        self.assertEqual((backup / 'source' / book.path.name).read_bytes(), before)
        hashes = ledger.mapping(cast(object, json.loads((backup / 'checksums.json').read_text())))
        self.assertIn('source/spot-prices.json', hashes)
        self.assertIn('source/charges/2026-01-14.json', hashes)
        self.assertIn('account.conf', hashes)
        self.assertFalse((self.state / LEDGER_MIGRATION_PENDING).exists())

    def test_apply_failures_before_json_keep_version_two(self) -> None:
        book, now = self.apply_fixture()
        before = book.path.read_bytes()
        rename = os.replace
        sync = atomic_file.sync_folder
        compare = ledger.CostLedger._compare_migration_copy  # pyright: ignore[reportPrivateUsage]
        checksums = ledger.CostLedger._migration_checksums  # pyright: ignore[reportPrivateUsage]

        for failure in ('restore', 'comparison', 'inputs', 'history replace', 'history sync', 'json replace'):
            with self.subTest(failure=failure):
                history = self.state / ledger.GATE_BOOKING_HISTORY_NAME
                history.unlink(missing_ok=True)

                def fail_replace(source: str | Path, target: str | Path) -> None:
                    path = Path(target)
                    if (failure == 'history replace' and path == history
                            or failure == 'json replace' and path == book.path):
                        raise OSError('fixture publication failure')
                    rename(source, target)

                def fail_sync(path: Path) -> None:
                    if failure == 'history sync' and path == self.state and history.exists():
                        raise OSError('fixture history sync failure')
                    sync(path)

                def compare_copy(source: ledger.CostLedger, copy: ledger.CostLedger, policy: Path,
                                 gate_settings: conf.ConfigRead, at: int, *,
                                 writers_drained: bool = False) -> tuple[dict[str, object], bool]:
                    report, matches = compare(source, copy, policy, gate_settings, at, writers_drained=writers_drained)
                    if failure == 'inputs':
                        self.costs({'monthly_limit_usd': '500'})
                    return report, matches and failure != 'comparison'

                def verify_backup(root: Path, *, durable: bool = False) -> dict[str, str]:
                    if failure == 'restore' and root.name == 'restored':
                        return {}
                    return checksums(root, durable=durable)

                with (mock.patch.object(os, 'replace', side_effect=fail_replace),
                      mock.patch.object(ledger, 'sync_folder', side_effect=fail_sync),
                      mock.patch.object(ledger.CostLedger, '_compare_migration_copy', compare_copy),
                      mock.patch.object(ledger.CostLedger, '_migration_checksums', staticmethod(verify_backup)),
                      redirect_stderr(StringIO())):
                    self.assertEqual(aws_target.report_ledger_migration(self.state, self.settings, now, apply=True), 1)
                self.assertEqual(book.path.read_bytes(), before)
                self.assertFalse(book.requires_gate_history())
                self.assertFalse((self.state / LEDGER_MIGRATION_PENDING).exists())

    def test_apply_refuses_a_busy_legacy_controller(self) -> None:
        book, now = self.apply_fixture()
        before = book.path.read_bytes()
        (self.state / 'up').mkdir()
        with exclusive(self.state / 'up' / 'controller.lock'), redirect_stderr(StringIO()) as errors:
            self.assertEqual(aws_target.report_ledger_migration(self.state, self.settings, now, apply=True), 1)
        self.assertIn('older writer', errors.getvalue())
        self.assertEqual(book.path.read_bytes(), before)
        self.assertFalse((self.state / LEDGER_MIGRATION_PENDING).exists())

    def test_apply_keeps_writers_fenced_after_json_sync_fails(self) -> None:
        book, now = self.apply_fixture()
        sync = atomic_file.sync_folder

        def fail_sync(path: Path) -> None:
            if path == self.state and book.requires_gate_history():
                raise OSError('fixture JSON sync failure')
            sync(path)

        with mock.patch.object(ledger, 'sync_folder', side_effect=fail_sync), redirect_stderr(StringIO()):
            self.assertEqual(aws_target.report_ledger_migration(self.state, self.settings, now, apply=True), 1)
        self.assertTrue(book.requires_gate_history())
        with self.assertRaises(LedgerWriterFenced):
            book.observe(ledger.InstanceObservation(now, 'stopped', 'fixture'))
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(aws_target.report_ledger_migration(self.state, self.settings, now, apply=True), 0)
        self.assertIn('"recovered": true', output.getvalue())
        book.observe(ledger.InstanceObservation(now, 'stopped', 'fixture'))

    def test_apply_fences_new_writers_and_drains_active_writers(self) -> None:
        book, now = self.apply_fixture()
        fenced = Event()
        write = atomic_file.write_text_atomic

        def publish_fence(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            write(path, text, new_file_mode=new_file_mode)
            if path == self.state / LEDGER_MIGRATION_PENDING:
                fenced.set()

        observation = ledger.InstanceObservation(now, 'stopped', 'fixture')
        with (ThreadPoolExecutor(max_workers=2) as pool, redirect_stdout(StringIO()),
              mock.patch('scripts.aws_target.controller_lock.write_text_atomic', side_effect=publish_fence)):
            with ledger_writer(self.state):
                migration = pool.submit(aws_target.report_ledger_migration, self.state, self.settings, now, apply=True)
                self.assertTrue(fenced.wait(TEST_HANG_GUARD_SECS))
                denied = pool.submit(book.observe, observation)
                with self.assertRaises(LedgerWriterFenced):
                    denied.result(TEST_HANG_GUARD_SECS)
                self.assertFalse(migration.done())
                book.observe(observation)
            self.assertEqual(migration.result(TEST_HANG_GUARD_SECS), 0)
        self.assertIn(observation, book.read_snapshot().observations)


class ConfigNumberReaderTests(unittest.TestCase):
    @repository_scan()
    def test_literal_numeric_readers_match_the_config_notes(self) -> None:
        _ = self.enterContext(mock.patch.object(fixture_conf_keys, 'ast', SCAN_AST))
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
            for node in ast.walk(source_tree(content, str(path))):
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
        directory = Path('fixture-state')
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        pause = mock.Mock()
        keep_running = iter((True, False))

        with mock.patch.object(aws_target, 'refresh_switch_on', return_value=False):
            self.assertEqual(aws_target.serve(settings, directory, run=run, pause=pause,
                keep_running=keep_running.__next__, code_version=lambda: 'fixture-version'), 0)

        run.assert_called_once_with([sys.executable, str(settings.parents[1] / 'scripts/aws_target/aws_target.py'),
            'tick', '--settings', str(settings), '--directory', str(directory)],
            timeout=int(values['account_refresh_timeout_seconds'].value), check=False, text=True)
        self.assertEqual(pause.call_args_list, [mock.call(1)] * int(values['account_refresh_interval_seconds'].value))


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
        published: list[Path] = []
        synced: list[int] = []
        lock_path = self.state / ledger.LAUNCH_JOURNAL_LOCK
        replace_at = os.replace
        fsync = os.fsync

        def check_sync(descriptor: int) -> None:
            status = os.fstat(descriptor)
            staged = any(os.path.samestat(path.stat(), status) for path in self.state.glob('.spot-prices.json.*.tmp'))
            if staged or os.path.samestat(self.state.stat(), status):
                with lock_path.open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fsync(descriptor)
            if staged:
                synced.append(status.st_ino)

        def check_replace(source: Path, target: Path) -> None:
            if target == self.state / 'spot-prices.json':
                self.assertIn(source.stat().st_ino, synced)
                with lock_path.open('a') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                published.append(target)
            replace_at(source, target)

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            del capture_output, text, timeout, check, env
            with lock_path.open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if 'describe-spot-price-history' in arguments:
                sizes = arguments[arguments.index('--instance-types') + 1:arguments.index('--product-descriptions')]
                reads.extend(sizes)
                return subprocess.CompletedProcess(arguments, 0, json.dumps({'SpotPriceHistory': [
                    {'InstanceType': size, 'AvailabilityZone': 'us-east-1a', 'SpotPrice': '0.52',
                     'Timestamp': datetime.fromtimestamp(now, UTC).isoformat()} for size in sizes]}), '')
            self.assertIn('get-service-quota', arguments)
            return subprocess.CompletedProcess(arguments, 0, '{"Quota":{"Value":8}}', '')

        with (mock.patch.object(plan_identity, 'plan_credentials',
                                side_effect=plan_identity.PlanIdentityRefused('The AWS plan key is missing.')),
              mock.patch.object(os, 'fsync', side_effect=check_sync),
              mock.patch.object(os, 'replace', side_effect=check_replace)):
            status = aws_target.snapshot(self.settings, self.state, execute=execute, clock=lambda: now)
        self.assertEqual(status, 0)
        self.assertEqual(published, [self.state / 'spot-prices.json'])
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

    def test_rebuilt_spot_hours_alert_only_for_the_over_limit_case(self) -> None:
        # Rebuild one interval per case from the saved bill hours and known stops.
        self.replace('run_cost_days', '9')
        self.configure_gate('machines=c7a.8xlarge cpu 32\ntest_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n')
        cases = (
            ('2026-11-30', 'c7a.8xlarge', 'ap-southeast-1', 1796075814, 1945, '0.337501', 1215, '', False),
            ('2026-12-02', 'g4dn.2xlarge', 'eu-west-3', 1796252489, 994, '0.164167', 591, '', False),
            # The guest reported boot at 04:50:48 UTC. The first-hour interruption accounts for the zero-hour bill.
            ('2026-12-03', 'g4dn.2xlarge', 'eu-north-1', 1796274937, 1510, '0', 1489, 'Server.SpotInstanceTermination', False),
            ('2026-12-03', 'g4dn.2xlarge', 'eu-south-1', 1796332431, 16876, '1.807222', 6506, '', False),
            ('2026-12-03', 'g4dn.2xlarge', 'eu-west-3', 1796334171, 17132, '2.225555', 8012, '', False),
            ('2026-12-03', 'g6.2xlarge', 'eu-west-3', 1796342400, 15336, '2.573055', 9263, '', False),
            ('2026-12-04', 'g6.2xlarge', 'eu-west-3', 1796429670, 59224, '13.826389', 49775, '', False),
            ('2026-12-05', 'c7a.8xlarge', 'us-east-2', 1796461200, 7200, '1.16', 3600, '', True),
        )
        for day, size, region, stopped, elapsed, billed, running, reason, alert in cases:
            with self.subTest(day=day, size=size, region=region):
                directory = self.state / f'{day}-{size}-{region}'
                book = ledger.CostLedger(directory)
                with book.transaction() as evidence:
                    evidence.gate_reservations.append(ledger.GateReservation(
                        'fixture', stopped - elapsed, stopped, Decimal(1), Decimal(0),
                        ledger.GateTerminated(stopped, 'i-fixture'), instance_type=size, region=region,
                        running_started_at=stopped - running).with_runtime_observation(
                            ledger.GateRuntimeObservation(stopped, 'terminated', reason)))
                start = instant(day + 'T00:00:00Z')
                end = start + 86400
                code = ledger.REGION_USAGE_PREFIXES[region][-1]
                usage = ((ledger.UsageTypeCost(f'{code}-SpotUsage:{size}', Decimal(1), Decimal(billed), 'Hrs'),)
                         if billed != '0' else ())
                write_settled_bill(directory, ledger.ChargeRead(
                    day, end + 1, start, end, Decimal(1), Decimal(0), Decimal(0), usage), self.settings)
                with mock.patch.object(aws_target, 'send_hours_gap', return_value=True) as notice:
                    self.assertEqual(aws_target.hours_gap_notices(
                        self.settings, directory, clock=lambda: instant('2026-12-08T00:00:00Z')), 0)
                self.assertEqual(notice.call_count, int(alert))

    def test_a_notice_kept_for_the_next_batch_counts_as_sent(self) -> None:
        # List 2249: send.py keeps a message for bob's next batch; the hourly service failed and sent it again each hour.
        for header, code, accepted in (('SENT: delivered', 0, True), ('KEPT: saved for the next batch to bob', 0, True),
                                       ('QUEUED: queued for bob', 1, True), ('FAILED: no route', 3, False),
                                       ('HELD: waits for review', 4, False)):
            with self.subTest(header=header):
                answer = subprocess.CompletedProcess(['send.py'], code, header + '\n', '')
                holder = duty_holder_fixture(staff.Duty.AWS_COST_CHANGES)
                with (mock.patch.object(staff, 'snapshot', return_value=staff.StaffSnapshot((holder,))),
                      mock.patch.object(switch, 'allowed', return_value=True),
                      mock.patch.object(subprocess, 'run', return_value=answer) as send):
                    self.assertEqual(aws_target.send_hours_gap('fixture notice', 5), accepted)
                command = cast(list[str], send.call_args.args[0])
                self.assertEqual(command[command.index('--to') + 1], f'staff:{holder.id}')

    def test_unreadable_settlement_policy_sends_no_gap_notice(self) -> None:
        self.remove('cost_explorer_unchanged_reads')
        errors = StringIO()
        with mock.patch.object(aws_target, 'send_hours_gap') as notice, redirect_stderr(errors):
            self.assertEqual(aws_target.hours_gap_notices(self.settings, self.state, clock=lambda: self.now), 0)
        notice.assert_not_called()
        self.assertIn('AWS bill settlement unavailable', errors.getvalue())
        self.assertIn('cost_explorer_unchanged_reads', errors.getvalue())

    def test_aws_notices_name_the_missing_duty_for_the_console_owner(self) -> None:
        holder = duty_holder_fixture(staff.Duty.AWS_GATE_FAULTS)
        owner = replace(holder, duties=())
        _ = write_config_fixture(conf.path('console'), f'owner.default={owner.id}\n')
        answer = subprocess.CompletedProcess([], 0, 'SENT: fixture', '')
        with (mock.patch.object(staff, 'snapshot', return_value=staff.StaffSnapshot((owner,))),
              mock.patch.object(switch, 'allowed', return_value=True),
              mock.patch.object(subprocess, 'run', return_value=answer) as send):
            self.assertTrue(aws_target.send_hours_gap('fixture cost', 5))
            self.assertTrue(aws_target.send_cpu_gate_image_notice(conf.read(self.settings), 'fixture image', urgent=True))
        for call, duty in zip(send.call_args_list, (staff.Duty.AWS_COST_CHANGES, staff.Duty.AWS_GATE_FAULTS), strict=True):
            command = cast(list[str], call.args[0])
            self.assertEqual(command[command.index('--to') + 1], f'staff:{owner.id}')
            self.assertIn(f'No staff row holds {duty}', command[command.index('--text') + 1])

    def test_gate_fault_and_image_notice_use_the_aws_gate_faults_holder(self) -> None:
        holder = duty_holder_fixture(staff.Duty.AWS_GATE_FAULTS)
        answer = subprocess.CompletedProcess([], 0, 'SENT: fixture', '')
        with (mock.patch.object(staff, 'snapshot', return_value=staff.StaffSnapshot((holder,))),
              mock.patch.object(subprocess, 'run', return_value=answer) as send):
            self.assertTrue(aws_target.send_cpu_gate_image_notice(conf.read(self.settings), 'fixture image', urgent=True))
            cloud_gate.alert_gate_fault('fixture-key', 'fixture gate fault')
        image, fault = send.call_args_list
        command = cast(list[str], image.args[0])
        self.assertEqual(command[command.index('--to') + 1], f'staff:{holder.id}')
        self.assertEqual(command[command.index('--text') + 1], 'fixture image')
        self.assertIn('--urgent', command)
        command = cast(list[str], fault.args[0])
        self.assertEqual(command[command.index('--to') + 1], f'staff:{holder.id}')
        self.assertEqual(command[command.index('--key') + 1], 'fixture-key')
        self.assertEqual(fault.kwargs['input'], 'fixture gate fault')


class CpuGateImageAlertTests(AwsSettingsFixture):
    now: int = 1000
    reads: list[str] = []
    images: dict[str, str] = {}
    description: str = ''
    notices: list[tuple[str, str, float, bool]] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        self.reads = []
        self.images = {'us-east-2': 'available', 'eu-west-1': 'pending'}
        self.notices = []
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            'XDG_STATE_HOME': str(self.root / 'xdg-state')})))
        self.configure_gate('regions=us-east-2 eu-west-1\npackages=git jq')
        self.configure('cpu_gate_image_check_interval_s=10\ncpu_gate_image_alert_repeat_s=30')
        revision = 'fixture-revision'
        _ = self.enterContext(mock.patch.object(aws_trial, 'host_nixpkgs_revision', return_value=revision))
        self.description = deploy.cpu_gate_image_description({'revision': revision, 'packages': ['git', 'jq']})
        _ = self.enterContext(mock.patch.object(aws_target, 'send_duty_notice', side_effect=self.keep_notice))

    def keep_notice(self, duty: staff.Duty, sender: str, message: str, timeout: float, *, urgent: bool = False) -> bool:
        self.assertIs(duty, staff.Duty.AWS_GATE_FAULTS)
        self.notices.append((sender, message, timeout, urgent))
        return True

    def execute(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check
        region = arguments[4]
        self.assertEqual(list(arguments[:9]), ['aws', '--profile', 'build-scaler', '--region', region,
                                               'ec2', 'describe-images', '--owners', 'self'])
        self.assertEqual(list(arguments[9:]), ['--filters', f'Name=description,Values={self.description}',
                                               '--output', 'json'])
        self.assertEqual((env or {}).get('AWS_MAX_ATTEMPTS'), '1')
        self.reads.append(region)
        state = self.images[region]
        if state == 'timeout':
            raise subprocess.TimeoutExpired(arguments, timeout)
        if state == 'command error':
            raise subprocess.CalledProcessError(2, arguments)
        if state == 'failed':
            return subprocess.CompletedProcess(arguments, 1, '',
                'An error occurred (UnauthorizedOperation) when calling the DescribeImages operation: '
                + 'Account 123456789012 cannot describe ami-deadbeef')
        return subprocess.CompletedProcess(arguments, 0, json.dumps({'Images': [
            {'Description': self.description, 'State': state},
            {'Description': 'old tools', 'State': 'available'},
        ]}), '')

    def tick(self, elapsed: int = 0) -> None:
        self.now += elapsed
        aws_target.cpu_gate_image_alert_tick(self.settings, self.state, execute=self.execute, clock=lambda: self.now)

    def test_missing_image_alert_waits_for_configured_check_and_repeat_intervals(self) -> None:
        self.tick()
        message = ('RED ALERT: CPU gate images are unavailable.\n'
                   'No current image: eu-west-1\n'
                   'Run the CPU gate image step.')
        notice = ('AWS CPU gate image check', message, 120, True)
        self.assertCountEqual(self.reads, self.images)
        self.assertEqual(self.notices, [notice])
        number = aws_target.CPU_GATE_IMAGE_ALERT
        self.assertEqual(active.active()[number], active.ActiveAlert(
            happened='No current image: eu-west-1', since=self.now,
            action='Run the CPU gate image step.', notice=message, sent_to='aws-gate-faults duty',
            clears='All gate regions have current images.'))
        self.tick(9)
        self.assertEqual(len(self.reads), 2)
        self.tick(1)
        self.assertEqual(len(self.reads), 4)
        self.assertEqual(self.notices, [notice])
        self.tick(20)
        self.assertEqual(self.notices, [notice, notice])
        self.assertEqual(active.active()[number].since, self.now - 30)

    def test_recovery_sends_one_plain_message(self) -> None:
        self.images['us-east-2'] = 'timeout'
        self.tick()
        self.notices.clear()
        self.images = dict.fromkeys(self.images, 'available')
        self.tick(10)
        self.assertEqual(active.active(), {})
        self.tick(10)
        self.assertEqual(self.notices, [('AWS CPU gate image check',
            'CPU gate images are in all 2 gate regions again.', 120, False)])

    def test_repeat_is_due_between_image_checks(self) -> None:
        self.configure('cpu_gate_image_alert_repeat_s=13')
        self.configure_targets('enabled.claude-aws=on')
        self.tick()
        self.tick(10)
        self.tick(2)
        self.assertEqual(len(self.reads), 4)
        self.assertEqual(len(self.notices), 1)

        with mock.patch.object(subprocess, 'Popen') as start:
            aws_target.start_cpu_gate_image_check(self.settings, self.state, self.now)
            start.assert_not_called()
            aws_target.start_cpu_gate_image_check(self.settings, self.state, self.now + 2)
            start.assert_called_once()
        self.tick(2)

        self.assertEqual(len(self.reads), 4)
        self.assertEqual(self.notices, [self.notices[0]] * 2)
        self.assertEqual(aws_target.read_cpu_gate_image_alert_state(
            self.state / aws_target.CPU_GATE_IMAGE_ALERT_STATE).get('last_send'), self.now)

    def test_all_regions_timeout_alerts_on_the_first_check(self) -> None:
        self.images = dict.fromkeys(self.images, 'timeout')
        self.configure('cpu_gate_image_alert_repeat_s=5')
        self.tick()
        row = 'All 2 gate regions: AWS gave no answer (timeout after 30 s)'
        action = 'Wait for the next AWS check.'
        message = '\n'.join(('RED ALERT: The CPU gate image check cannot read AWS.',
                             row, 'Do not build the images again. The check reads AWS again at the next check.'))
        self.assertCountEqual(self.reads, self.images)
        self.assertEqual(self.notices, [('AWS CPU gate image check', message, 120, True)])
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT], active.ActiveAlert(
            happened=row, since=self.now, action=action, notice=message, sent_to='aws-gate-faults duty',
            clears='All gate regions have current images.'))
        self.tick(5)
        self.assertCountEqual(self.reads, self.images)
        self.assertEqual(self.notices, [('AWS CPU gate image check', message, 120, True)] * 2)

    def test_all_regions_missing_uses_one_line(self) -> None:
        self.images = dict.fromkeys(self.images, 'pending')
        self.tick()
        row = 'All 2 gate regions: no current image'
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].happened, row)
        self.assertEqual(self.notices[0][1].splitlines(), [
            'RED ALERT: CPU gate images are unavailable.', row, 'Run the CPU gate image step.'])

    def test_read_failures_group_regions_by_reason(self) -> None:
        self.configure_gate('regions=us-east-2 eu-west-1 us-west-2 us-east-1\npackages=git jq')
        self.images = {'us-east-2': 'timeout', 'eu-west-1': 'timeout', 'us-west-2': 'command error',
                       'us-east-1': 'available'}
        self.tick()
        rows = ['AWS gave no answer (timeout after 30 s): us-east-2, eu-west-1',
                'command exited with status 2: us-west-2']
        self.assertCountEqual(self.reads, self.images)
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].happened.splitlines(), rows)
        self.assertEqual(self.notices[0][1].splitlines()[1:-1], rows)

    def test_read_failure_alert_keeps_the_redacted_aws_error_line(self) -> None:
        self.images['eu-west-1'] = 'failed'
        self.tick()
        self.assertEqual(len(self.notices), 1)
        _, message, _, urgent = self.notices[0]
        self.assertTrue(urgent)
        self.assertEqual(message.splitlines()[1],
            'An error occurred (UnauthorizedOperation) when calling the DescribeImages '
            + 'operation: Account [redacted] cannot describe [redacted]: eu-west-1')
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].notice, message)

    def test_command_error_alert_omits_the_command(self) -> None:
        self.images['eu-west-1'] = 'command error'
        self.tick()
        self.assertEqual(self.notices[0][1].splitlines()[1],
                         'command exited with status 2: eu-west-1')

    def test_mixed_alert_shows_both_groups_and_actions(self) -> None:
        self.images['us-east-2'] = 'timeout'
        self.tick()
        missing = 'No current image: eu-west-1'
        read_failed = 'AWS gave no answer (timeout after 30 s): us-east-2'
        message = '\n'.join(('RED ALERT: CPU gate images are unavailable.', missing, 'Run the CPU gate image step.',
                             'RED ALERT: The CPU gate image check cannot read AWS.', read_failed,
                             'Do not build the images again. The check reads AWS again at the next check.'))
        self.assertEqual(self.notices, [('AWS CPU gate image check', message, 120, True)])
        alert = active.active()[aws_target.CPU_GATE_IMAGE_ALERT]
        self.assertEqual(alert.happened, f'{missing}\n{read_failed}')
        self.assertEqual(alert.action,
            'Run the CPU gate image step for missing images and wait for the next AWS check for read failures.')
        self.assertEqual(alert.notice, message)

    def test_legacy_alert_state_reads_both_failures(self) -> None:
        path = self.state / aws_target.CPU_GATE_IMAGE_ALERT_STATE
        _ = path.write_text(json.dumps({'last_check': self.now, 'last_send': self.now, 'failures': {
            'eu-west-1': 'no available image for the live package list',
            'us-east-2': "read failed (Command '['aws', '--profile', 'build-scaler']' timed out after 30 seconds)",
        }}))
        self.assertEqual(aws_target.read_cpu_gate_image_alert_state(path), {
            'last_check': self.now, 'last_send': self.now, 'failures': {
                'eu-west-1': {'state': 'missing', 'reason': 'no available image for the live package list'},
                'us-east-2': {'state': 'read failed', 'reason': 'an earlier read failed'},
            },
        })
        self.configure('cpu_gate_image_alert_repeat_s=5')
        self.tick(5)
        self.assertEqual(self.reads, [])
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].happened,
                         'No current image: eu-west-1\nan earlier read failed: us-east-2')

    def test_key_refusal_stops_queued_reads_and_preserves_the_last_result(self) -> None:
        self.tick()
        self.reads.clear()
        self.notices.clear()
        self.images['eu-west-1'] = 'available'
        path = self.state / aws_target.CPU_GATE_IMAGE_ALERT_STATE
        previous_state = aws_target.read_cpu_gate_image_alert_state(path)
        previous_alert = active.active()[aws_target.CPU_GATE_IMAGE_ALERT]
        self.now += 10

        def refuse_after_read(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                              check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            result = self.execute(arguments, capture_output=capture_output, text=text, timeout=timeout,
                                  check=check, env=env)
            key_refusal.write(self.state, key_refusal.KeyRefused('AuthFailure', self.now, off_seen=False))
            return result

        with mock.patch.object(aws_target, 'ThreadPoolExecutor', return_value=ThreadPoolExecutor(max_workers=1)):
            aws_target.cpu_gate_image_alert_tick(self.settings, self.state, execute=refuse_after_read,
                                                 clock=lambda: self.now)
        self.assertEqual(self.reads, ['us-east-2'])
        self.assertEqual(aws_target.read_cpu_gate_image_alert_state(path), previous_state)
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT], previous_alert)
        self.assertEqual(self.notices, [])

    def test_switch_off_silences_the_alert(self) -> None:
        _ = (self.root / 'alerts.conf').write_text(f'off={aws_target.CPU_GATE_IMAGE_ALERT}\n')
        self.tick()
        self.assertCountEqual(self.reads, self.images)
        self.assertEqual(self.notices, [])
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].sent_to, '—')
        self.images['eu-west-1'] = 'available'
        self.tick(10)
        self.assertEqual(active.active(), {})
        self.assertEqual(self.notices, [])

    def test_muted_recovery_resets_the_repeat_deadline(self) -> None:
        self.tick()
        alert_config = self.root / 'alerts.conf'
        _ = alert_config.write_text(f'off={aws_target.CPU_GATE_IMAGE_ALERT}\n')
        self.images['eu-west-1'] = 'available'
        self.tick(10)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(active.active(), {})
        self.assertNotIn('last_send', aws_target.read_cpu_gate_image_alert_state(
            self.state / aws_target.CPU_GATE_IMAGE_ALERT_STATE))

        _ = alert_config.write_text('off=none\n')
        self.images['eu-west-1'] = 'pending'
        self.tick(10)
        self.assertEqual(self.notices, [self.notices[0]] * 2)
        self.assertEqual(active.active()[aws_target.CPU_GATE_IMAGE_ALERT].since, self.now)

    def test_controller_tick_starts_the_check_when_due(self) -> None:
        self.configure_targets('enabled.claude-aws=on')
        with (mock.patch.object(aws_target.AccountRefresh, 'tick'),
              mock.patch.object(subprocess, 'Popen') as start):
            self.assertEqual(aws_target.controller_tick(self.settings, self.state, clock=lambda: self.now), 0)
            self.tick()
            self.assertEqual(aws_target.controller_tick(self.settings, self.state, clock=lambda: self.now), 0)
        start.assert_called_once_with([sys.executable, str(Path(aws_target.__file__).resolve()), 'cpu-gate-image-check',
                                       '--settings', str(self.settings), '--directory', str(self.state)],
                                      stdin=subprocess.DEVNULL, start_new_session=True)

    def test_controller_starts_image_check_before_account_refresh_times_out(self) -> None:
        self.configure_targets('enabled.claude-aws=on')
        calls: list[str] = []

        def start(*_args: object, **_kwargs: object) -> None:
            calls.append('start')

        def timeout() -> None:
            calls.append('refresh')
            raise subprocess.TimeoutExpired('fixture refresh', 45)

        with (mock.patch.object(subprocess, 'Popen', side_effect=start),
              mock.patch.object(aws_target.AccountRefresh, 'tick', side_effect=timeout),
              redirect_stderr(StringIO())):
            self.assertEqual(aws_target.controller_tick(self.settings, self.state, clock=lambda: self.now), 1)
        self.assertEqual(calls, ['start', 'refresh'])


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

    def test_collector_saves_missing_credentials_for_the_page(self) -> None:
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 1, '', 'Unable to locate credentials. Private fixture detail.')

        request = aws_target.spot_placement_requests(conf.read_or_repository('cloud_gate'))[0]
        api = aws_target.AwsCli('fixture', self.regions[0], 5, execute)
        reading = aws_target.read_spot_placement(api, request, self.now)
        ledger.write_spot_placement_scores(self.state, (reading,), self.now)
        self.assertEqual(ledger.read_spot_placement_scores(self.state),
                         (ledger.SpotPlacementFailure(request, self.now, 'no credentials'),))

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


class QuotaHistoryFailureTests(unittest.TestCase):
    def test_collector_saves_failure_causes_with_the_plan_executor(self) -> None:
        region = 'us-east-1'
        credential = mock.Mock(spec=plan_identity.PlanCredentials, environment=mock.Mock(return_value={}))
        cases = (
            ('Unable to locate credentials. Private detail.', 'no credentials'),
            ('An error occurred (InvalidClientTokenId) when calling the '
             + 'ListRequestedServiceQuotaChangeHistoryByQuota operation: Private key detail', 'no credentials'),
            ('An error occurred (AccessDeniedException) when calling the '
             + 'ListRequestedServiceQuotaChangeHistoryByQuota operation: Private user cannot perform '
             + 'servicequotas:GetServiceQuota', 'missing permission (servicequotas:GetServiceQuota)'),
            (subprocess.TimeoutExpired('private command', 1), 'timeout'),
        )
        for error, reason in cases:
            with self.subTest(reason=reason):
                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    if isinstance(error, str):
                        return subprocess.CompletedProcess(arguments, 1, '', error)
                    raise error

                with mock.patch.object(plan_identity, 'plan_credentials', return_value=credential):
                    row, = aws_target.read_snapshot_quota_requests((region,), 30, execute)
                expected = {'state': 'read_failed', 'reason': reason}
                self.assertEqual(quota_requests.request_record(row.standard), expected)
                self.assertEqual(quota_requests.request_record(row.gpu), expected)


class AccountRefreshServiceTests(AwsSettingsFixture):
    def test_service_reports_failure_restarts_and_clears_on_a_good_tick(self) -> None:
        self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=off')
        for name in ('send', 'postmaster', 'codex_daemon'):
            _ = write_config_fixture(self.root / f'{name}.conf')
        first = duty_holder_fixture(staff.Duty.AWS_NOTICES, 'first-holder')
        next_holder = duty_holder_fixture(staff.Duty.AWS_NOTICES, 'next-holder')
        holder = first
        deliveries: list[list[str]] = []
        sample = ''
        fail_delivery = False

        def command(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if argv[0] == 'systemctl':
                self.assertEqual(argv, ['systemctl', '--user', 'show', '--property=NRestarts,MainPID', '--',
                                        'aws-target.service'])
                return subprocess.CompletedProcess(argv, 0, sample, '')
            if argv[0] == 'git':
                return git_only(argv, **options)
            self.assertIn('send.py', [Path(argument).name for argument in argv])
            deliveries.append(argv)
            path = self.state / aws_target.SERVICE_RESTART_STATE
            with exclusive(path.with_suffix('.lock'), wait=False) as access:
                self.assertEqual(access, LockResult.ACQUIRED)
            aws_target.deliver_service_restart(path, self.settings)
            if fail_delivery:
                return subprocess.CompletedProcess(argv, 3, 'FAILED: fixture\n', '')
            return subprocess.CompletedProcess(argv, 1, 'QUEUED: fixture\n', '')

        # The code-change exit and its restart send no notice.
        cases = ((100, 0, True, 1, False, 0, False), (101, 1, False, 1, False, 0, False),
                 (102, 3, False, 1, True, 1, True), (102, 3, False, 1, False, 2, True),
                 (102, 3, False, 0, False, 2, False), (103, -1, False, 1, False, 2, False),
                 (103, 3, False, 1, False, 2, False), (104, 0, False, 1, False, 2, False),
                 (105, 1, False, 1, False, 3, True))
        with (mock.patch.dict(os.environ, {
                  **config_environment(self.root), 'XDG_STATE_HOME': str(self.root / 'alerts-state'),
              }),
              mock.patch.object(subprocess, 'run', side_effect=command),
              mock.patch.object(staff, 'snapshot', side_effect=lambda: staff.StaffSnapshot((holder,))),
              mock.patch.object(switch, 'allowed', return_value=True), redirect_stderr(StringIO()) as errors):
            for pid, count, code_change, tick_status, fail_delivery, sends, visible in cases:
                with self.subTest(pid=pid, count=count, sends=sends):
                    sample = f'NRestarts={count}\nMainPID={pid}\n'
                    versions = iter(('old', 'new' if code_change else 'old'))
                    running = iter((True, False))
                    run = mock.Mock(return_value=subprocess.CompletedProcess([], tick_status))
                    with mock.patch.object(os, 'getpid', return_value=pid):
                        self.assertEqual(aws_target.serve(self.settings, self.state, run=run, pause=lambda _: None,
                            keep_running=running.__next__, code_version=versions.__next__, monitor_restarts=True),
                            int(code_change))
                    if code_change:
                        run.assert_not_called()
                    self.assertEqual(len(deliveries), sends, errors.getvalue())
                    self.assertEqual(77 in active.active(), visible)
                    if visible and not fail_delivery:
                        self.assertEqual(active.active()[77].sent_to, f'Queued to staff:{holder.id}', errors.getvalue())
                    if fail_delivery:
                        holder = next_holder
            self.assertIn('cannot read the service restart count', errors.getvalue())
        self.assertEqual(len(deliveries), 3)
        sent, retry, later = deliveries
        self.assertEqual(sent[sent.index('--key') + 1], retry[retry.index('--key') + 1])
        self.assertNotEqual(retry[retry.index('--key') + 1], later[later.index('--key') + 1])
        self.assertEqual(sent[sent.index('--to') + 1], f'staff:{first.id}')
        self.assertEqual(retry[retry.index('--to') + 1], f'staff:{next_holder.id}')
        self.assertEqual(later[later.index('--text') + 1],
                         'aws-target.service restarted. NRestarts is 1. Check the service journal.')

    def tick_times(self, *, enabled: bool, enable_after: int | None = None,
                   disable_in_first_tick: bool = False, enable_in_first_tick: bool = False) -> list[float]:
        self.configure_targets(f'enabled.claude-aws={"on" if enabled else "off"}\nenabled.hana-gpu=off')
        elapsed = 0.0
        ticks: list[float] = []

        def pause(seconds: float) -> None:
            nonlocal elapsed
            before = elapsed
            elapsed += seconds
            if enable_after is not None and before < enable_after <= elapsed:
                self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=on')

        def run(arguments: list[str], *, timeout: float, check: bool, text: bool) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[2], 'tick')
            self.assertEqual(timeout, 45)
            self.assertFalse(check)
            self.assertTrue(text)
            if disable_in_first_tick and not ticks:
                self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=off')
            if enable_in_first_tick and not ticks:
                self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=on')
            ticks.append(elapsed)
            return subprocess.CompletedProcess(arguments, 0, '', '')

        status = aws_target.serve(self.settings, self.state, run=run, pause=pause,
                                  keep_running=lambda: len(ticks) < 2, code_version=lambda: 'fixture')
        self.assertEqual(status, 0)
        return ticks

    def test_service_starts_the_first_tick_at_once(self) -> None:
        self.assertEqual(self.tick_times(enabled=True)[0], 0)

    def test_service_uses_saved_values_from_legacy_refresh_keys(self) -> None:
        self.configure('account_refresh_interval_seconds=17\naccount_refresh_timeout_seconds=29')
        settings = self.settings.read_text().replace('account_refresh_interval_seconds=', 'refresh_interval_s=')
        settings = settings.replace('account_refresh_timeout_seconds=', 'refresh_timeout_s=')
        current_keys = ('\n# whole: 1..\naccount_refresh_interval_seconds=31\n'
                        + '# whole: 1..\naccount_refresh_timeout_seconds=43\n')
        self.configure_targets('enabled.claude-aws=off\nenabled.hana-gpu=off')
        for current, interval, timeout in (('', 17, 29), (current_keys, 31, 43)):
            with self.subTest(current_keys=bool(current)):
                _ = self.settings.write_text(settings + current)
                run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
                pause = mock.Mock()
                keep_running = iter((True, False))
                with conf.diagnostics(report=False) as warnings:
                    self.assertEqual(aws_target.serve(self.settings, self.state, run=run, pause=pause,
                        keep_running=keep_running.__next__, code_version=lambda: 'fixture'), 0)
                self.assertEqual(warnings, [])
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.kwargs['timeout'], timeout)
                self.assertEqual(pause.call_args_list, [mock.call(1)] * interval)
                self.assertEqual(self.settings.read_text(), settings + current)

    def test_service_ends_the_pause_when_aws_turns_on(self) -> None:
        for second in (1, 4):
            with self.subTest(second=second):
                self.assertEqual(self.tick_times(enabled=False, enable_after=second), [0, second])

    def test_service_starts_the_next_tick_at_once_when_aws_turns_on_during_a_tick(self) -> None:
        self.assertEqual(self.tick_times(enabled=False, enable_in_first_tick=True), [0, 0])

    def test_service_waits_the_full_interval_when_the_switch_stays_the_same(self) -> None:
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.tick_times(enabled=enabled), [0, 60])

    def test_service_detects_activation_after_the_first_tick_turns_aws_off(self) -> None:
        self.assertEqual(self.tick_times(enabled=True, enable_after=1, disable_in_first_tick=True), [0, 1])

    def test_service_checks_a_missing_switch_file_without_recovery_or_warnings(self) -> None:
        (self.root / 'build_targets.conf').unlink()
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        pause = mock.Mock()
        keep_running = iter((True, False))
        with (mock.patch.object(conf, '_committed_settings', return_value=()) as recovery,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(aws_target.serve(self.settings, self.state, run=run, pause=pause,
                keep_running=keep_running.__next__, code_version=lambda: 'fixture'), 0)
        self.assertEqual(recovery.call_count, 0)
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(pause.call_args_list, [mock.call(1)] * 60)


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
        for target in ('hana-gpu', 'cargo-aws'):
            with self.subTest(target=target):
                self.starts.clear()
                self.configure_targets('enabled.claude-aws=off\nenabled.hana-aws=off\n'
                    + f'enabled.hana-gpu={"on" if target == "hana-gpu" else "off"}\n'
                    + f'enabled.cargo-aws={"on" if target == "cargo-aws" else "off"}')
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
        with mock.patch.object(atomic_file, 'prepared_replacement', side_effect=OSError('disk fixture')), \
             self.assertRaises(OSError):
            _ = self.read()
        first = len(self.reads)
        self.now += 60
        self.tick()
        self.assertEqual(self.read(), 0)
        self.assertEqual((self.starts, len(self.reads)), ([], first))
