"""Test Mac Linux commands."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import fcntl
from functools import partial
import io
import os
from pathlib import Path
import subprocess
from typing import final
import unittest
from unittest.mock import Mock, patch
from scripts.build_queue import admission_protocol as wire, admission_wire, first_step, placement
from scripts.build_targets import mac_linux
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.gate_state_paths import DEFAULT_GATE_STATE_DIR
from scripts.production import affected_modules, gate
from scripts.production.gate_routes import GateJobKind, GateResultUnknown, GateRun, ModuleCoverage, TreeSelection
from scripts.production.test_checkpoint_gate import GatePlacementFixture
from scripts.test_times.gate_record import NoGateTimeLimit
from scripts.build_targets.mac_linux_test_support import (
    CHECKOUT,
)
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


@final
class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_lost_full_bundle_arm_acknowledgement_settles_after_recovery(self) -> None:
        self.placed = replace(self.placed, attempt=f'{45:032x}')
        episode = self.placed.episode
        (self.repo / 'scripts/fixture/test_added.py').touch()
        arm = mac_linux.arm_guest

        def lose_retry_reply(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
            if attempt.endswith(mac_linux.FULL_BUNDLE_RETRY_SUFFIX):
                with patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'missing-arm-ack'}):
                    return arm(settings, attempt)
            return arm(settings, attempt)

        with (patch.dict(os.environ, {'FIXTURE_PROBED_MAIN': self.git('rev-parse', 'origin/main')}),
              patch.object(mac_linux, 'arm_guest', lose_retry_reply)):
            outcome = self.route()
        assert isinstance(outcome, mac_linux.GuestNotStarted), outcome
        self.assertTrue(outcome.settlement_required)
        self.assertIn('did not acknowledge the armed deadline', outcome.reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'arm')
        self.assertFalse((self.guest_home / 'build').exists())
        self.assertIsInstance(mac_linux.settlement(episode, 45), placement.Pending)
        mac_linux.reconcile_guest_end(episode, 45)
        self.assertEqual(mac_linux.settlement(episode, 45), placement.Settled())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'arm', 'fence')

    def test_unknown_guest_main_uses_full_bundle_with_cause(self) -> None:
        self.use_fixture_checkout()
        with patch.dict(os.environ, {'FIXTURE_PROBED_MAIN': 'f' * 40}):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assert_bundle(result, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.SOURCE_LACKS_BASE, 'first')
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_copy_rescues_edits_after_main_moves(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route('leave-edit'), GateRun)
        main = self.guest_home / '.claude'
        checkout = self.guest_home / 'build/claude/mac-linux'
        _ = (self.repo / 'scripts/fixture/test_added.py').touch()
        result = self.route()
        assert isinstance(result, GateRun), result
        rescue = subprocess.check_output(['git', '-C', str(main), 'for-each-ref', '--format=%(refname)',
                                          'refs/rescue/'], text=True).strip()
        saved = subprocess.check_output(['git', '-C', str(main), 'show', f'{rescue}:history.txt'], text=True)
        self.assertEqual(saved, 'copy edit\n')
        self.assertEqual((checkout / 'history.txt').read_text(encoding='utf-8'), 'old source\n')

    def test_selected_modules_keep_subset_coverage(self) -> None:
        self.use_fixture_checkout()
        tree = self.git('rev-parse', 'HEAD^{tree}')
        with (patch.dict(os.environ, {'FIXTURE_MODULE_SECONDS': '7'}),
              patch.object(mac_linux, 'read_settings', wraps=mac_linux.read_settings) as settings):
            result = self.route(selected=TreeSelection(('scripts/fixture/test_second.py',), tree),
                                module_time_limit_s=None)
        settings.assert_called_once()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(result.coverage, ModuleCoverage.SUBSET)
        self.assertEqual([job.module for job in result.jobs], ['test_second.py'])
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_runs_type_checks_with_the_selected_tests(self) -> None:
        self.use_fixture_checkout()
        tree = self.git('rev-parse', 'HEAD^{tree}')
        result = self.route(selected=TreeSelection(('scripts/fixture/test_second.py',), tree),
                            type_dirs=('scripts/fixture', str(self.repo / 'scripts/lib')))
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed, result.jobs)
        module, types = result.jobs
        self.assertEqual((module.kind, module.module), (GateJobKind.TEST_MODULE, 'test_second.py'))
        self.assertIs(types.kind, GateJobKind.TYPE_CHECK)
        self.assertEqual(types.output, 'Type check: scripts/fixture, scripts/lib\n')
        self.assertEqual(result.module_skips, {'scripts/fixture/test_second.py': 1})
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_enables_failure_reruns_and_reports_the_pass_on_natedev(self) -> None:
        self.use_fixture_checkout()
        self.use_real_gate_report()
        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'rerun-alone',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
              redirect_stdout(io.StringIO()) as output):
            result = gate.run_gate_suites(self.repo, full=True, module_time_limit_s=3,
                                          target=gate.MacLinuxAssignment(self.placed))
        self.assertTrue(result.passed)
        attempts = [job for job in result.executions if job.module == 'test_first.py']
        self.assertEqual([job.returncode for job in attempts], [1, 0])
        self.assertEqual(attempts[0].output.strip(), 'fixture first failure')
        label = '--- fixture/test_first.py passed on rerun alone; first run exit=1 ---'
        self.assertEqual(output.getvalue().splitlines().count(label), 2)
        self.assertEqual(output.getvalue().count(f'{label}\n  fixture first failure\n'), 2)
        self.assertIn('Mac Linux guest gate passed: 2 modules', output.getvalue())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_selected_guest_uses_the_candidate_rerun_limit(self) -> None:
        self.use_fixture_checkout()
        _ = write_config_fixture(conf.path('gate'), 'rerun.max_failed_modules=1\n')
        _ = write_config_fixture(self.repo / 'config/gate.conf', 'rerun.max_failed_modules=0\n')
        _ = write_config_fixture(self.repo / 'config/build_targets.conf')
        runner = self.repo / 'scripts/test_times/module_run.py'
        runner.parent.mkdir()
        _ = runner.write_text(
            'from pathlib import Path\n'
            + 'attempt = Path("target/fixture-rerun")\n'
            + 'if not attempt.exists():\n'
            + '    attempt.touch()\n'
            + '    print("fixture first failure")\n'
            + '    raise SystemExit(1)\n')
        _ = self.git('add', '.')
        _ = self.git('commit', '-qm', 'Set the candidate rerun limit')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        result = self.route('candidate-rerun-limit', selected=TreeSelection(('scripts/fixture/test_first.py',), tree))
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertFalse(result.passed, result.jobs)
        first, = result.executions
        self.assertEqual(first.returncode, 1)
        self.assertIn('fixture first failure', first.output)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_host_prints_streamed_and_structured_guest_reports(self) -> None:
        self.use_real_gate_report()
        for scenario, status, lines in (
            ('rerun-alone', 0, ('--- fixture/test_first.py passed on rerun alone; first run exit=1 ---',)),
            ('rerun-red', 2, ('--- fixture/test_first.py first run exit=1 ---',
                              '--- fixture/test_first.py rerun alone exit=2 ---')),
        ):
            with (self.subTest(scenario=scenario),
                  patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': scenario,
                                          'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
                  redirect_stdout(io.StringIO()) as output,
                  redirect_stderr(io.StringIO()) as errors):
                result = gate.run_gate_suites(self.repo, full=True, module_time_limit_s=3,
                                              target=gate.MacLinuxAssignment(self.placed))
                self.assertEqual(result.passed, status == 0)
                attempts = [job.returncode for job in result.executions if job.module == 'test_first.py']
                self.assertEqual(attempts, [1, status])
                streamed = output.getvalue()
                for line in lines:
                    self.assertIn(line, streamed.splitlines())
                self.assertIn('Gate tests: ', streamed)
                if status == 0:
                    self.assertIn('Rerun alone: fixture/test_first.py passed', streamed)
                    self.assertIn('Mac Linux guest gate passed: 2 modules', streamed)
                else:
                    self.assertIn('Mac Linux guest gate failed', errors.getvalue())
                    self.assertIn(f'{lines[0]}\n  fixture first failure', errors.getvalue())
                    self.assertIn('--- fixture/test_first.py exit=2 ---\n  fixture second failure', errors.getvalue())

    def test_host_keeps_the_module_failure_tail_when_ssh_drops(self) -> None:
        self.use_real_gate_report()
        with (patch.dict(os.environ, {'FIXTURE_REPORT_FAULT': 'drop'}),
              redirect_stdout(io.StringIO()) as output,
              self.assertRaisesRegex(GateResultUnknown, 'fixture SSH dropped after the first failure')):
            _ = self.route('rerun-red')
        self.assertIn('--- fixture/test_first.py exit=1 ---\n  fixture first failure', output.getvalue())
        self.assertNotIn('Gate tests:', output.getvalue())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_host_prints_structured_failures_with_missing_or_discarded_frames(self) -> None:
        self.use_real_gate_report()
        for fault in ('missing-frame', 'discarded-frame'):
            with (self.subTest(fault=fault),
                  patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'rerun-red', 'FIXTURE_REPORT_FAULT': fault}),
                  redirect_stdout(io.StringIO()) as output,
                  redirect_stderr(io.StringIO()) as errors):
                run = gate.run_gate_suites(self.repo, full=True, module_time_limit_s=3,
                                          target=gate.MacLinuxAssignment(self.placed))
                self.assertFalse(run.passed)
                self.assertIn('Runner: 2 modules', output.getvalue())
                self.assertIn('--- fixture/test_first.py exit=2 ---\n  fixture second failure', errors.getvalue())
                self.assertNotIn('fixture second failure', output.getvalue())

    def test_guest_refuses_when_the_type_check_tool_is_missing(self) -> None:
        self.use_fixture_checkout()
        missing = self.root / 'missing-basedpyright'
        with patch.dict(os.environ, {'GATE_BASEDPYRIGHT': str(missing)}):
            reason = self.unconfirmed(self.route(type_dirs=('scripts',)))
        self.assertTrue(reason.startswith('SSH or source stream exited 1:'), reason)
        self.assertIn(f'The guest cannot find the type-check tool {missing}', reason)
        self.assertIn('Guest cleanup: ended', reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_installs_the_natedev_type_checker_version(self) -> None:
        self.use_fixture_checkout()
        environment = {key: value for key, value in os.environ.items() if key != 'GATE_BASEDPYRIGHT'}
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(gate, 'type_checker_requirement', return_value='basedpyright==9.9.9')):
            reason = self.unconfirmed(self.route(type_dirs=('scripts',)))
        self.assertIn('The guest cannot install basedpyright==9.9.9: fixture uv installs nothing', reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_missing_type_tool_on_guest_and_natedev_ends_the_gate_red(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = guest = replace(fixture.guest, attempt=f'{48:032x}')
        path = fixture.assignment_file
        sidecar = path.with_name('progress')
        local = replace(fixture.local, grant=replace(fixture.local.grant, max_path=str(self.root / 'gate.max')))
        _ = write_config_fixture(self.registry.with_name('build_admission.conf'))
        _ = write_config_fixture(self.registry.with_name('gate.conf'))
        admission_wire.write_assignment(path, wire.Assignment(guest))
        fixture.report_failure.return_value = wire.DispatchStatus(guest, placement.CurrentAssignment(),
            placement.PermissionConsumed(1.0), retry=placement.RetryAt(1.0))
        attempts: list[tuple[str, int]] = []
        missing = self.root / 'missing-uv'

        def run() -> subprocess.CompletedProcess[str]:
            grant = admission_wire.read_assignment(path)
            target = (gate.LocalGateAssignment(grant.grant, grant.assignment.owner, sidecar)
                      if isinstance(grant, wire.LocalPlacementGranted) else gate.MacLinuxAssignment(grant.assignment))
            error = ''
            try:
                result = gate.run_gate_suites(self.repo, ('scripts',), full=True, target=target)
                status = int(not result.passed)
            except gate.MacLinuxTookNoRun as refused:
                status, error = refused.status, str(refused)
                self.assertIn(f'The guest cannot find the type-check tool {missing}', error)
            attempts.append((grant.assignment.destination.target, status))
            return subprocess.CompletedProcess(fixture.request.constraints.command, status, '', error)

        def place_again(request: wire.PlacementRequest) -> None:
            self.assertEqual(request, fixture.request)
            admission_wire.write_assignment(path, local)

        place = Mock(side_effect=place_again)
        run_types = partial(gate.run_suites, machine=gate.WholeMachine(), selected=gate.SelectedModules(()),
                            time_limit=NoGateTimeLimit('type tool fixture'))
        with (patch.dict(os.environ, {'GATE_UV': str(missing),
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main'),
                                     'BUILDLOG_PLACEMENT_FILE': str(path)}),
              patch.object(gate, 'module_runner', return_value=CHECKOUT / 'scripts/test_times/module_run.py'),
              patch.object(gate, 'run_suites', side_effect=run_types),
              patch.object(gate, 'release_local_gate') as release,
              redirect_stdout(io.StringIO()) as output):
            result = first_step.run_gate_with_placement(run, path, fixture.request, place)
        self.assertEqual(attempts, [('mac-linux', 79), ('natedev', 1)], result.stderr)
        self.assertEqual(result.returncode, 1)
        self.assertIn('basedpyright: RED\n  type-check venv missing:', output.getvalue())
        self.assertIn(str(missing), output.getvalue())
        refusal = wire.parse_request(fixture.report_file.read_bytes())
        assert isinstance(refusal, wire.ClaimFailure), refusal
        self.assertEqual((refusal.assignment, refusal.reason), (guest, placement.MAC_LINUX_START_UNCONFIRMED))
        fixture.report_failure.assert_called_once_with(refusal)
        place.assert_called_once_with(fixture.request)
        release.assert_called_once_with(gate.LocalGateAssignment(local.grant, guest.owner, sidecar), 1)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_command_request_runs_the_argv_in_the_fixed_folder_and_proves_the_end(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        state = Path(DEFAULT_GATE_STATE_DIR)
        cache = Path(*state.parts[1:], affected_modules.FACT_CACHE_NAME)
        kept = self.guest_home / 'build/claude/main' / state.name / cache.name
        for status in (0, 4):
            program = ('import os, sys\nfrom pathlib import Path\n'
                       + f'cache = Path.home() / {str(cache)!r}\n'
                       + ('assert cache.read_bytes() == b"0"\n' if status else 'assert not cache.exists()\n')
                       + f'cache.write_bytes({str(status).encode()!r})\n'
                       + f'print("guest ran in", os.getcwd(), flush=True)\nsys.exit({status})\n')
            script = self.repo / 'scripts/fixture/hand.py'
            _ = script.write_text(program, encoding='utf-8')
            command = mac_linux.GuestCommand(settings)
            try:
                with patch.dict(os.environ):
                    _ = os.environ.pop('GATE_STATE_DIR', None)
                    process = command.start(self.repo, ['python3', 'scripts/fixture/hand.py'], work='hand-made',
                                            unit='caller', bootstrap=self.root / 'bootstrap.tar',
                                            checked={script: program.encode()})
                with process:
                    output, _ = process.communicate(timeout=60)
            finally:
                command.finish()
            self.assertEqual(process.returncode, status, output)
            self.assertEqual(kept.read_bytes(), str(status).encode())
            ending = f'guest ran in {self.guest_home / "build/claude/mac-linux"}\n'
            if status == 4:
                storage = mac_linux.guest_temporary_storage()
                ending += f'\n/tmp was in memory with a limit of {storage.limit_bytes / 2**30:g} GiB.\n'
            self.assertTrue(output.decode().endswith(ending), output)
            # start reads the start line, so the process output does not hold it.
            self.assertNotIn(mac_linux.RUN_START.encode(), output)
            self.assertEqual(self.git('for-each-ref', 'refs/mac-linux'), '')
            self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_command_request_refuses_a_guest_file_that_natedev_did_not_read(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        command = mac_linux.GuestCommand(settings)
        write = "from pathlib import Path; Path('target/run.sh').write_text('echo unread')"
        try:
            process = command.start(self.repo, ['python3', '-c', write], work='hand-made', unit='caller',
                                    bootstrap=self.root / 'bootstrap.tar', checked={})
            with process:
                output, _ = process.communicate(timeout=60)
        finally:
            command.finish()
        self.assertEqual(process.returncode, 0, output)
        # The guest retains the file in target/ between runs.
        command = mac_linux.GuestCommand(settings)
        with self.assertRaisesRegex(mac_linux.GuestRefusedCommand, 'The guest refuses the command word target/run.sh: '
                                    + r'the guest has a file at /\S+/target/run\.sh, and natedev read no file there\.'):
            try:
                _ = command.start(self.repo, ['bash', 'target/run.sh'], work='hand-made', unit='caller',
                                  bootstrap=self.root / 'bootstrap.tar', checked={})
            finally:
                command.finish()
        self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_command_request_with_a_busy_run_lock_is_refused_at_once_with_no_end_proof(self) -> None:
        command = mac_linux.GuestCommand(mac_linux.read_settings(conf.read(self.registry)))
        lock = self.run_lock()
        lock.parent.mkdir(parents=True)
        with lock.open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(mac_linux.GuestNotLocked, '^The guest run lock is held.$'):
                try:
                    _ = command.start(self.repo, ['python3', '-c', 'print(1)'], work='hand-made', unit='caller',
                                      bootstrap=self.root / 'bootstrap.tar', checked={})
                finally:
                    command.finish()
        assert command.process is not None and command.process.stdout is not None
        self.assertTrue(command.process.stdout.closed)
        self.assertEqual(command.process.returncode, mac_linux.GUEST_NOT_LOCKED_STATUS)
        self.assertEqual(self.git('for-each-ref', 'refs/mac-linux'), '')
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run'])

    def test_dirty_modules_are_included_in_the_snapshot(self) -> None:
        self.use_fixture_checkout()
        (self.repo / 'scripts/fixture/test_added.py').touch()
        result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual([job.module for job in result.jobs], ['test_added.py', 'test_first.py', 'test_second.py'])
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')


if __name__ == '__main__':
    _ = unittest.main()
