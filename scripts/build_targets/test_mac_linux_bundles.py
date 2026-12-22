"""Test Mac Linux bundles."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tarfile
from typing import cast
import unittest
from unittest.mock import patch
from scripts.build_queue import admission_records
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_queue.snapshot_codec import UNKNOWN_CALLER
from scripts.build_targets import mac_linux
from scripts.lint.memory_test_support import write_private_build_roots
from scripts.mac_test import claim_state
from scripts.production import gate
from scripts.production.gate_routes import GateRun, TreeSelection
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_rows_23_27_guest_refuses_an_incoming_cargo_config_hidden_by_the_sandbox(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        config = self.root / 'cargo.toml'
        checkout = self.guest_home / 'build/claude/mac-linux'
        _ = config.write_text(f'[build]\ntarget-dir = "{checkout}"\n')
        link = self.repo / '.cargo/config.toml'
        link.parent.mkdir()
        link.symlink_to(Path(f'/proc/{os.getpid()}/root') / config.relative_to('/'))
        self.assertEqual(link.read_text(), config.read_text())
        _ = self.git('add', '.cargo/config.toml')
        _ = self.git('commit', '-qm', 'add a Cargo config link')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        result = self.route()

        self.assertIn(f'inside a Cargo target directory ({checkout})', self.not_started(result))
        self.assertEqual((main / '.cargo/config.toml').readlink(), link.readlink())
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assertFalse(old_bootstrap.parent.exists())

    def test_rows_23_27_guest_uses_default_cargo_home_for_empty_and_unset_values(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        cargo = self.repo / '.cargo/config.toml'
        cargo.parent.mkdir()
        _ = cargo.write_text('[build]\nbuild-dir = "{cargo-cache-home}/../build"\n')
        _ = self.git('add', '.cargo/config.toml')
        _ = self.git('commit', '-qm', 'set the incoming Cargo build folder')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        for set_empty in (False, True):
            with self.subTest(set_empty=set_empty), patch.dict(os.environ):
                if set_empty:
                    os.environ['CARGO_HOME'] = ''
                else:
                    _ = os.environ.pop('CARGO_HOME', None)
                result = self.route()
                self.assertIn(
                    f'inside a Cargo target directory ({self.guest_home / "build"})', self.not_started(result))
                self.assertFalse(old_bootstrap.parent.exists())
                self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
                self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), self.git('rev-parse', 'HEAD'))
                self.assertEqual((main / '.cargo/config.toml').read_text(), cargo.read_text())

    def test_rows_23_27_guest_checks_live_links_and_relative_cargo_home_after_reset(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        settings = self.repo / 'cargo-settings.toml'
        safe = '[build]\njobs = 2\n'
        unsafe = '[build]\ntarget-dir = "../build"\n'
        _ = settings.write_text(safe)
        _ = self.git('add', settings.name)
        _ = self.git('commit', '-qm', 'add guest Cargo settings')
        old_head = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', old_head)
        self.assertIsInstance(self.route(), GateRun)

        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        cargo_link = main / '.cargo/config.toml'
        cargo_link.parent.mkdir()
        cargo_link.symlink_to('../cargo-settings.toml')
        output = main / 'output'
        output.symlink_to('../build', target_is_directory=True)

        for case in ('retained config link', 'relative Cargo home', 'build root link'):
            with self.subTest(case=case):
                environment: dict[str, str] = {}
                reason = 'inside a Cargo target directory'
                if case == 'retained config link':
                    _ = settings.write_text(unsafe)
                    _ = self.git('add', settings.name)
                elif case == 'relative Cargo home':
                    _ = settings.write_text(safe)
                    cargo_home = self.repo / 'cargo-home'
                    cargo_home.mkdir()
                    _ = (cargo_home / 'config.toml').write_text(unsafe)
                    _ = self.git('add', settings.name, cargo_home.name)
                    environment['CARGO_HOME'] = cargo_home.name
                else:
                    config = self.repo / 'config/build_folders.conf'
                    write_private_build_roots(config, Path('~/.claude/output'))
                    (self.repo / 'output').mkdir()
                    _ = (self.repo / 'output/proof').write_text('The incoming directory.')
                    _ = self.git('add', 'config/build_folders.conf', 'output/proof')
                    reason = 'inside a Git checkout'
                _ = self.git('commit', '-qm', case)
                _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

                with patch.dict(os.environ, environment):
                    result = self.route()

                self.assertIn(reason, self.not_started(result))
                revision = self.git('rev-parse', 'HEAD')
                self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
                self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), revision)
                self.assertFalse(old_bootstrap.parent.exists())
                self.assertEqual(cargo_link.readlink(), Path('../cargo-settings.toml'))
                if case == 'retained config link':
                    self.assertEqual(cargo_link.read_text(), unsafe)
                else:
                    self.assertEqual(cargo_link.read_text(), safe)
                if case == 'relative Cargo home':
                    self.assertEqual((main / 'cargo-home/config.toml').read_text(), unsafe)
                if case == 'build root link':
                    self.assertFalse(output.is_symlink())
                    self.assertEqual((output / 'proof').read_text(), 'The incoming directory.')
                else:
                    self.assertEqual(output.readlink(), Path('../build'))

    def test_run_guest_keeps_output_in_a_folder_without_a_worktree(self) -> None:
        self.use_fixture_checkout()
        checkout = self.guest_home / 'build/claude/mac-linux'
        output = checkout / 'target/fixture-output'
        output.parent.mkdir(parents=True)
        _ = output.write_text('warm output\n', encoding='utf-8')
        inode = output.stat().st_ino

        result = self.route()

        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(output.read_text(encoding='utf-8'), 'warm output\n')
        self.assertEqual(output.stat().st_ino, inode)
        self.assertEqual(self.git_at(checkout, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_gate_replaces_offload_source_and_keeps_its_cargo_output(self) -> None:
        self.use_fixture_checkout()
        checkout = self.guest_home / 'build/claude/mac-linux'
        output = checkout / 'target/fixture-output'
        output.parent.mkdir(parents=True)
        _ = output.write_text('offload output\n', encoding='utf-8')
        inode = output.stat().st_ino
        _ = (checkout / 'history.txt').write_text('offload source\n', encoding='utf-8')
        extra = checkout / 'offload-only.txt'
        _ = extra.write_text('offload source\n', encoding='utf-8')

        result = self.route()

        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(output.read_text(encoding='utf-8'), 'offload output\n')
        self.assertEqual(output.stat().st_ino, inode)
        self.assertEqual((checkout / 'history.txt').read_text(encoding='utf-8'), 'old source\n')
        self.assertFalse(extra.exists())
        self.assertEqual(self.git_at(checkout, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_copy_uses_the_job_unit(self) -> None:
        self.use_fixture_checkout()
        with patch.dict(os.environ, {'FIXTURE_EXPECTED_UNIT': 'checkpoint-owner'}):
            result = self.route(gate_job=StepJob('integrate', unit='checkpoint-owner'))
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_nightly_owner_without_a_unit_gets_a_numbered_copy(self) -> None:
        self.use_fixture_checkout()
        owner_variables = dict.fromkeys(admission_records.OWNER_VARIABLES, '')
        with patch.dict(os.environ, {**owner_variables, 'CLAUDE_SESSION_NAME': 'nightly',
                                     'BUILDLOG_UNIT': '',
                                     'FIXTURE_EXPECTED_UNIT': 'c410c68e-7115-552d-b80c-bbaa69545d75'}):
            result = self.route(gate_job=StepJob('test-nightly', branch='main'))
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_gate_without_an_owner_refuses_before_guest_contact(self) -> None:
        owner_variables = dict.fromkeys((*admission_records.OWNER_VARIABLES, 'BUILDLOG_UNIT'), '')
        with (patch.dict(os.environ, owner_variables),
              patch.object(admission_records, 'family_owner',
                           return_value=admission_records.OwnerNotGiven('systemd · fixture.service')),
              patch.object(admission_records, 'folder_owner', return_value='')):
            result = self.route(gate_job=StepJob('test-nightly', branch='main'))
        self.assertEqual(result, 'mac-linux: the gate has no owner unit for a numbered copy')
        self.assertEqual(self.trace.read_text(), '')
        self.assertEqual(self.consumed, ())

    def test_unknown_caller_with_a_session_gets_a_numbered_copy(self) -> None:
        self.use_fixture_checkout()
        owner = admission_records.QueueCaller('detached-nightly-session', UNKNOWN_CALLER, '')
        with (patch.object(admission_records, 'request_owner', return_value=owner),
              patch.dict(os.environ, {'FIXTURE_EXPECTED_UNIT': '269f6b52-0174-51c0-a5fc-a785808a5512'})):
            result = self.route(gate_job=StepJob('test-nightly', branch='main'))
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_unknown_caller_without_a_session_refuses_before_guest_contact(self) -> None:
        owner = admission_records.QueueCaller('', UNKNOWN_CALLER, '')
        with patch.object(admission_records, 'request_owner', return_value=owner):
            result = self.route(gate_job=StepJob('test-nightly', branch='main'))
        self.assertEqual(result, 'mac-linux: the gate has no owner unit for a numbered copy')
        self.assertEqual(self.trace.read_text(), '')
        self.assertEqual(self.consumed, ())

    def test_full_and_delta_bundles_run_the_committed_runner_with_its_modules(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        candidate_main = self.git('rev-parse', 'origin/main')
        selected = TreeSelection(('scripts/fixture/test_first.py',), self.git('rev-parse', 'HEAD^{tree}'))
        runner = self.runner_repo / mac_linux.RUNNER_PATH
        runner_code = runner.read_text(encoding='utf-8')
        for form, reason in ((mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN),
                             (mac_linux.BundleForm.DELTA, mac_linux.BundleReason.DELTA)):
            with self.subTest(form=form):
                # Advance only the runner. Each transfer must send the new commit.
                module = self.runner_repo / 'scripts/fixture/runner_only.py'
                _ = module.write_text(f'REVISION = {form.value!r}\n', encoding='utf-8')
                _ = runner.write_text(runner_code.replace(
                    'from scripts.build_queue import admission_records, execution_identity',
                    'from scripts.fixture.runner_only import REVISION\n'
                    + f'assert REVISION == {form.value!r}\n'
                    + 'from scripts.build_queue import admission_records, execution_identity', 1), encoding='utf-8')
                _ = self.git_at(self.runner_repo, 'add', 'scripts')
                _ = self.git_at(self.runner_repo, 'commit', '-qm', 'Advance the guest runner')
                commit = self.git_at(self.runner_repo, 'rev-parse', 'HEAD')
                result = self.route(selected=selected)
                assert isinstance(result, mac_linux.MacLinuxGateRun), result
                self.assertTrue(result.passed)
                self.assertEqual([job.module for job in result.jobs], ['test_first.py'])
                self.assertEqual((result.bundle_form, result.bundle_reason), (form, reason))
                self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD', 'origin/main').splitlines(),
                                 [candidate_main, candidate_main])
                self.assertEqual(self.git_at(main, 'cat-file', '-t', commit), 'commit')
                self.assertFalse((main / 'scripts/fixture/runner_only.py').exists())
                stream = (self.root / 'source.payload').read_bytes()
                with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
                    self.assertEqual(archive.getnames(), ['request.json'])
                    request = archive.extractfile('request.json')
                    assert request is not None
                    row = cast(mac_linux.GuestRequest, json.load(request))
                    self.assertEqual(row['runner_commit'], commit)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_dirty_runner_scripts_refuse_the_guest_before_claim_or_ssh(self) -> None:
        runner = self.runner_repo / mac_linux.RUNNER_PATH
        original = runner.read_text()
        for changed in (runner, runner.with_name('untracked.py')):
            with self.subTest(path=changed.name):
                _ = changed.write_text('# Changed runner source.\n', encoding='utf-8')
                with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'runner scripts have uncommitted changes'):
                    _ = mac_linux.checkout_source(self.repo)
                self.assertIn('runner scripts have uncommitted changes', self.not_started(self.route()))
                self.assert_guest_clean()
                self.assertEqual(self.consumed, ())
                if changed == runner:
                    _ = runner.write_text(original, encoding='utf-8')

    def test_runner_index_flags_refuse_even_a_clean_runner(self) -> None:
        runner = self.runner_repo / mac_linux.RUNNER_PATH
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                _ = self.git_at(self.runner_repo, 'update-index', f'--{flag}', '--', mac_linux.RUNNER_PATH)
                try:
                    with self.assertRaisesRegex(mac_linux.GuestTookNoRun, flag):
                        _ = mac_linux.runner_commit(self.repo)
                    _ = runner.write_text('# Hidden runner change.\n', encoding='utf-8')
                    with self.assertRaisesRegex(mac_linux.GuestTookNoRun, flag):
                        _ = mac_linux.runner_commit(self.repo)
                finally:
                    _ = self.git_at(self.runner_repo, 'update-index', f'--no-{flag}', '--', mac_linux.RUNNER_PATH)
                    _ = self.git_at(self.runner_repo, 'restore', '--', mac_linux.RUNNER_PATH)
        self.assert_guest_clean()

    def test_runner_scripts_must_match_the_captured_commit(self) -> None:
        initial = self.git_at(self.runner_repo, 'rev-parse', 'HEAD')
        runner = self.runner_repo / mac_linux.RUNNER_PATH
        with runner.open('a', encoding='utf-8') as script:
            _ = script.write('\n# Change the runner.\n')
        _ = self.git_at(self.runner_repo, 'commit', '-qam', 'Change the runner')
        changed = self.git_at(self.runner_repo, 'rev-parse', 'HEAD')
        _ = self.git_at(self.runner_repo, 'checkout', '-q', '--detach', initial)
        checked_git = gate.checked_git

        def advance_after_capture(folder: Path, *arguments: str) -> str:
            result = checked_git(folder, *arguments)
            if arguments[0] == 'rev-parse' and arguments[-1] == 'HEAD':
                _ = self.git_at(self.runner_repo, 'checkout', '-q', '--detach', changed)
            return result

        with (patch.object(gate, 'checked_git', advance_after_capture),
              self.assertRaisesRegex(mac_linux.GuestTookNoRun, 'runner scripts have uncommitted changes')):
            _ = mac_linux.runner_commit(self.repo)
        self.assertEqual(self.git_at(self.runner_repo, 'status', '--porcelain'), '')
        self.assert_guest_clean()

    def test_delta_updates_main_and_reuses_the_fixed_folder(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        checkout = self.guest_home / 'build/claude/mac-linux'
        first = self.route()
        assert isinstance(first, mac_linux.MacLinuxGateRun), first
        old_main = self.git('rev-parse', 'origin/main')
        use_stamp = checkout / 'target/fixture-output'
        use_stamp.touch()
        (self.repo / 'scripts/fixture/test_first.py').unlink()
        _ = self.git('commit', '-qam', 'advance main')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        (self.repo / 'scripts/fixture/test_added.py').touch()
        _ = self.git('add', '.')
        _ = self.git('commit', '-qm', 'candidate change')
        second = self.route()
        assert isinstance(second, mac_linux.MacLinuxGateRun), second
        self.assert_bundle(second, mac_linux.BundleForm.DELTA, mac_linux.BundleReason.DELTA, 'first', 'delta')
        assert isinstance(second.bundle_bytes, int) and isinstance(first.bundle_bytes, int)
        self.assertLess(second.bundle_bytes, first.bundle_bytes)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD', 'origin/main').splitlines(),
                         [self.git('rev-parse', 'origin/main')] * 2)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD^'), old_main)
        self.assertEqual(self.git_at(checkout, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assertFalse((main / 'scripts/fixture/test_first.py').exists())
        self.assertFalse((main / 'scripts/fixture/test_added.py').exists())
        self.assertTrue((checkout / 'scripts/fixture/test_added.py').exists())
        self.assertTrue(use_stamp.is_file())
        self.assertTrue(checkout.with_suffix('.lease.json').is_file())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_empty_guest_repository_takes_first_bundle_and_then_empty_delta(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        _ = self.git_at(self.guest_home, 'init', '-q', '--initial-branch=main', str(main))
        first = self.route()
        assert isinstance(first, mac_linux.MacLinuxGateRun), first
        self.assert_bundle(first, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN, 'first')
        result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assert_bundle(result, mac_linux.BundleForm.DELTA, mac_linux.BundleReason.DELTA, 'first', 'delta')
        assert isinstance(result.bundle_bytes, int) and isinstance(first.bundle_bytes, int)
        self.assertLess(result.bundle_bytes, first.bundle_bytes)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_guest_missing_prerequisite_retries_once_with_a_full_bundle(self) -> None:
        (self.repo / 'scripts/fixture/test_added.py').touch()
        attempts: list[tuple[str, claim_state.ClaimIdentity]] = []
        paths = claim_state.state_paths('mac')
        arm = mac_linux.arm_guest

        def record_arm(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
            claim, = claim_state.read_claims(paths)
            attempts.append((attempt, claim_state.claim_identity(claim.record)))
            return arm(settings, attempt)

        with (patch.dict(os.environ, {'FIXTURE_PROBED_MAIN': self.git('rev-parse', 'origin/main')}),
              patch.object(mac_linux, 'arm_guest', record_arm)):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        (first_attempt, first_claim), (retry_attempt, retry_claim) = attempts
        self.assertEqual(retry_attempt, first_attempt + mac_linux.FULL_BUNDLE_RETRY_SUFFIX)
        self.assertNotEqual(first_claim, retry_claim)
        self.assertEqual(claim_state.read_claims(paths), ())
        self.assert_bundle(result, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.GUEST_LACKS_PREREQUISITE,
                           'delta', 'first')
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'arm', 'run', 'cleanup')


if __name__ == '__main__':
    _ = unittest.main()
