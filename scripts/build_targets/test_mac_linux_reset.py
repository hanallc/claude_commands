"""Test Mac Linux reset."""

from __future__ import annotations

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from scripts.build_targets import mac_linux
from scripts.lib import build_folders
from scripts.lib.build_copies_test_support import (
    FixedRegistrationKillPoint, fixed_registration_snapshot, private_copy_config,
)
from scripts.lint.memory_test_support import write_private_build_roots
from scripts.production.gate_routes import GateRun
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_copy_can_retry_after_a_partial_upload(self) -> None:
        main = self.guest_home / '.claude'
        self.assertIsInstance(self.route(), GateRun)
        _ = (self.repo / 'scripts/fixture/test_added.py').touch()
        reason = self.unconfirmed(self.route('disconnect'))
        self.assertTrue(reason.startswith('SSH or source stream exited 1:'), reason)
        self.assertEqual((main / 'history.txt').read_text(encoding='utf-8'), 'old source\n')
        self.assertFalse((main / 'scripts/fixture/test_added.py').exists())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')
        retry = self.route()
        assert isinstance(retry, GateRun), retry
        self.assertTrue(retry.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup', 'probe', 'arm', 'run', 'cleanup')

    def test_run_guest_uses_the_configured_fixed_folder_and_recovers_its_saved_path(self) -> None:
        self.use_fixture_checkout()
        name = 'fixture-build'
        config = self.repo / 'config/build_folders.conf'
        write_private_build_roots(config, Path('~') / name)
        _ = self.git('commit', '-qam', 'configure the guest build root')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        checkout = self.guest_home / name / 'claude/mac-linux'
        marker = build_folders.copy_keep_file(checkout)
        guest_config = self.guest_home / '.claude/config/build_folders.conf'
        finish = mac_linux.GuestEndWait.run

        def change_root_before_proof(wait: mac_linux.GuestEndWait) -> None:
            record = self.guest_home / '.claude/.git' / f'{mac_linux.GUEST_FOLDER_RECORD_PREFIX}.{wait.armed.attempt}'
            try:
                self.assertEqual(record.read_text(encoding='utf-8').strip(), str(checkout))
                self.assertEqual(marker.read_text(encoding='utf-8').strip(), str(record))
                write_private_build_roots(guest_config, Path('~/other-build'))
            finally:
                finish(wait)
            self.assertFalse(record.exists())

        with (patch.dict(os.environ, {'FIXTURE_BUILD_ROOT': name}),
              patch.object(mac_linux.GuestEndWait, 'run', change_root_before_proof)):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertTrue((checkout / 'target').is_dir())
        self.assertFalse(marker.exists())
        self.assertFalse((self.guest_home / 'other-build').exists())
        self.assertFalse((self.guest_home / 'build').exists())

    def test_run_guest_refuses_a_leftover_before_writing_records(self) -> None:
        configuration = private_copy_config(self.root)
        source = self.repo
        request = self.root / "request.json"
        _ = request.write_text(json.dumps({"attempt": "retry", "unit": "retry", "commit": self.git("rev-parse", "HEAD")}))
        with patch.dict(os.environ, configuration.environment), chdir(source):
            repository = build_folders.repo_word(source)
            folder = self.root / "build" / repository / mac_linux.TARGET
            stage = source / ".git/mac-linux-worktree"
            stage.mkdir()
            _ = (stage / "data").write_bytes(b"saved work")
            (folder / "target").mkdir(parents=True)
            _ = (folder / "target/cache").write_text("Cargo output")
            _ = (folder / "local-work").write_text("fixed folder work")
            attempt = source / ".git" / f"{mac_linux.GUEST_FOLDER_RECORD_PREFIX}.retry"
            smoke = self.root / ".local/state/mac-queue/smoke-folders"
            before = fixed_registration_snapshot(self.root / "build", source, attempt, smoke)
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                result = mac_linux.run_guest(request)
            self.assertEqual(result, 1)
            self.assertEqual(output.getvalue().strip(), mac_linux.run_refused_line("retry"))
            self.assertIn(f"{folder}: incomplete fixed checkout registration", errors.getvalue())
            self.assertIn(f"  staging folder: {stage}", errors.getvalue())
            self.assertEqual(fixed_registration_snapshot(self.root / "build", source, attempt, smoke), before)

    def test_run_guest_refuses_a_registration_killed_after_the_start_mark(self) -> None:
        self.assert_guest_refuses_killed_registration(FixedRegistrationKillPoint.BEFORE_GIT)

    def test_run_guest_refuses_a_registration_killed_during_rescue(self) -> None:
        self.assert_guest_refuses_killed_registration(FixedRegistrationKillPoint.DURING_RESCUE)

    def test_run_guest_refuses_a_build_root_inside_its_checkout(self) -> None:
        self.use_fixture_checkout()
        config = self.repo / 'config/build_folders.conf'
        write_private_build_roots(config, Path('~/.claude/build'))
        _ = self.git('commit', '-qam', 'configure an invalid guest build root')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        result = self.route()

        self.assertIn('inside a Git checkout', self.not_started(result))
        self.assertFalse((self.guest_home / '.claude/build').exists())
        self.assertFalse((self.guest_home / 'build').exists())

    def test_guest_runs_one_fresh_reset_after_a_stop_before_reset(self) -> None:
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        proof = 'publication-proof.txt'
        _ = (self.repo / proof).write_text('The interrupted revision.\n')
        _ = self.git('add', proof)
        _ = self.git('commit', '-qm', 'add the publication proof file')
        interrupted = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', interrupted)

        with self.stop_guest_before('git reset --hard -q "$origin_main"'):
            self.assertIn('Guest cleanup: ended', self.unconfirmed(self.route()))

        self.assertFalse(bootstrap.exists())
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), interrupted)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), interrupted)
        self.assertFalse((main / proof).exists())

        _ = (self.repo / proof).write_text('The next revision.\n')
        _ = self.git('commit', '-qam', 'change the publication proof file')
        revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', revision)
        bootstrap.mkdir()
        _ = (bootstrap / 'old-data').touch()
        resets = self.root / 'guest-reset-revisions'
        run_shell = mac_linux.run_shell

        def record_resets(settings: mac_linux.GuestSettings, source: mac_linux.CheckoutSource,
                          bootstrap_bytes: int, armed: mac_linux.ArmedGuestAttempt) -> str:
            shell = run_shell(settings, source, bootstrap_bytes, armed)
            statement = f'bootstrap="$PWD/{mac_linux.BOOTSTRAP_DIR}"\n'
            self.assertIn(statement, shell)
            trace = (
                'git() {\n'
                + '    if [[ "$1" == reset ]]; then\n'
                + '        test ! -e "$bootstrap/old-data" || return 1\n'
                + '        printf "%s\\n" "$4" >> "$FIXTURE_GUEST_RESET_REVISIONS"\n'
                + '    fi\n'
                + '    command git "$@"\n'
                + '}\n'
            )
            return shell.replace(statement, statement + trace, 1)

        with (patch.object(mac_linux, 'run_shell', record_resets),
              patch.dict(os.environ, {'FIXTURE_GUEST_RESET_REVISIONS': str(resets)})):
            self.assertIsInstance(self.route(), GateRun)

        self.assertEqual(resets.read_text().splitlines(), [revision])
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), revision)
        self.assertEqual((main / proof).read_text(), 'The next revision.\n')
        self.assertEqual(self.git_at(main, 'status', '--porcelain'), '')
        self.assertFalse(bootstrap.exists())

    def test_row_206_guest_reset_fails_while_the_index_lock_exists(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        index = main / '.git/index'
        old_index = index.read_bytes()
        proof = 'lock-proof.txt'
        _ = (self.repo / proof).write_text('The incoming revision.\n')
        _ = self.git('add', proof)
        _ = self.git('commit', '-qm', 'add the reset proof file')
        revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', revision)
        lock = main / '.git/index.lock'
        _ = lock.write_bytes(b'Fixture stale Git lock.\n')

        reason = self.not_started(self.route())

        self.assertIn('index.lock', reason)
        self.assertEqual(lock.read_bytes(), b'Fixture stale Git lock.\n')
        self.assertEqual(index.read_bytes(), old_index)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), revision)
        self.assertFalse((main / proof).exists())
        self.assertFalse(bootstrap.exists())

        lock.unlink()
        self.assertIsInstance(self.route(), GateRun)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), revision)
        self.assertEqual((main / proof).read_text(), 'The incoming revision.\n')
        self.assertFalse(bootstrap.exists())

    def test_rows_23_27_guest_placement_refusal_keeps_the_reset_revision(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        config = self.repo / 'config/build_folders.conf'
        original_config = config.read_bytes()
        write_private_build_roots(config, Path('~/.claude/build'))
        _ = (self.repo / 'history.txt').write_text('The incoming source.\n')
        _ = self.git('commit', '-qam', 'configure an invalid guest build root')
        rejected_revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', rejected_revision)

        result = self.route()

        self.assertIn('inside a Git checkout', self.not_started(result))
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), rejected_revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), rejected_revision)
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())
        self.assertEqual((main / 'history.txt').read_text(), 'The incoming source.\n')

        _ = config.write_bytes(original_config.replace(b'forms.build.mac-linux=per-repository',
                                                       b'forms.build.mac-linux=per-unit'))
        _ = self.git('commit', '-qam', 'configure an invalid guest folder form')
        rejected_revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', rejected_revision)

        result = self.route()

        reason = self.not_started(result)
        self.assertIn('forms.build.mac-linux: the build folder form must be per-repository', reason)
        self.assertNotIn('InvalidFolderForm:', reason)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD', 'origin/main').splitlines(), [rejected_revision] * 2)
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())

        _ = config.write_bytes(original_config)
        _ = (self.repo / 'history.txt').write_text('old source\n')
        _ = self.git('commit', '-qam', 'restore a valid guest build root')
        revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', revision)

        self.assertIsInstance(self.route(), GateRun)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
        self.assertEqual((main / 'history.txt').read_text(), 'old source\n')
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())

    def test_guest_checks_placement_with_an_older_archived_runner(self) -> None:
        self.use_fixture_checkout()
        runner = self.runner_repo / mac_linux.RUNNER_PATH
        source, dispatch, _ = runner.read_text(encoding='utf-8').partition("\nif __name__ == '__main__':\n")
        self.assertTrue(dispatch)
        # The older runner enters the allocator when the second argument has a new flag.
        _ = runner.write_text(source + dispatch + """    if sys.argv[2:3] == ['--check-placement']:
        raise SystemExit(check_guest_placement(Path(sys.argv[1])))
    raise SystemExit(run_guest(Path(sys.argv[1])))
""", encoding='utf-8')
        _ = self.git_at(self.runner_repo, 'commit', '-qam', 'Use the older guest entry')
        config = self.repo / 'config/build_folders.conf'
        _ = config.write_bytes(config.read_bytes().replace(b'forms.build.mac-linux=per-repository',
                                                           b'forms.build.mac-linux=per-unit'))
        _ = self.git('commit', '-qam', 'configure an invalid guest folder form')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        result = self.route()

        reason = self.not_started(result)
        self.assertIn('forms.build.mac-linux: the build folder form must be per-repository', reason)
        self.assertNotIn('InvalidFolderForm:', reason)
        self.assertFalse((self.guest_home / 'build/claude/mac-linux').exists())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_rows_23_27_guest_checks_incoming_cargo_after_reset(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        bootstrap.mkdir()
        old_bootstrap = bootstrap / 'old-data'
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        (self.repo / '.cargo').mkdir()
        _ = (self.repo / '.cargo/config.toml').write_text('[build]\ntarget-dir = "../build"\n')
        _ = (self.repo / 'history.txt').write_text('The incoming source.\n')
        _ = self.git('add', '.cargo/config.toml', 'history.txt')
        _ = self.git('commit', '-qm', 'set incoming Cargo output to the fixed build root')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        result = self.route()

        self.assertIn('inside a Cargo target directory', self.not_started(result))
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())
        self.assertEqual((main / 'history.txt').read_text(), 'The incoming source.\n')
        self.assertTrue((main / '.cargo/config.toml').exists())

    def test_rows_23_27_guest_checks_incoming_cargo_output_symlink_after_reset(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        (self.repo / '.cargo').mkdir()
        _ = (self.repo / '.cargo/config.toml').write_text('[build]\ntarget-dir = "output"\n')
        (self.repo / 'output').symlink_to('../build', target_is_directory=True)
        _ = self.git('add', '.cargo/config.toml', 'output')
        _ = self.git('commit', '-qm', 'add a Cargo output link to the fixed build root')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        result = self.route()

        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assertEqual((main / 'output').readlink(), Path('../build'))
        self.assertTrue((main / '.cargo/config.toml').exists())
        self.assertIn('inside a Cargo target directory', self.not_started(result))

    def test_rows_23_27_guest_checks_cargo_target_env_after_reset(self) -> None:
        self.use_fixture_checkout()
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        checkout = self.guest_home / 'build/claude/mac-linux'
        _ = (self.repo / 'history.txt').write_text('The incoming source.\n')
        _ = self.git('commit', '-qam', 'change the incoming source')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        with patch.dict(os.environ, {'CARGO_TARGET_DIR': str(checkout)}):
            result = self.route()

        self.assertIn(f'inside a Cargo target directory ({checkout})', self.not_started(result))
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), self.git('rev-parse', 'HEAD'))

    def test_guest_refuses_a_global_core_worktree_before_reset(self) -> None:
        self.use_fixture_checkout()
        self.assert_guest_refuses_git_worktree_redirect('core.worktree')

    def test_guest_refuses_git_work_tree_before_reset(self) -> None:
        self.use_fixture_checkout()
        self.assert_guest_refuses_git_worktree_redirect('GIT_WORK_TREE')

    def test_guest_refuses_an_include_added_to_a_linked_global_config_by_reset(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        config = self.repo / 'guest.gitconfig'
        initial = '[user]\n\tname = Guest Fixture\n'
        _ = config.write_text(initial)
        _ = self.git('add', config.name)
        _ = self.git('commit', '-qm', 'add the tracked Git configuration')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertIsInstance(self.route(), GateRun)

        live_config = main / config.name
        global_config = self.guest_home / 'global.gitconfig'
        global_config.symlink_to(live_config)
        self.assertEqual(global_config.read_text(), initial)
        updated = '[include]\n\tpath = absent.gitconfig\n'
        _ = config.write_text(updated)
        _ = self.git('commit', '-qam', 'add an include to the tracked Git configuration')
        revision = self.git('rev-parse', 'HEAD')
        _ = self.git('update-ref', 'refs/remotes/origin/main', revision)

        with patch.dict(os.environ, {'FIXTURE_GUEST_GIT_CONFIG_GLOBAL': str(global_config)}):
            reason = self.not_started(self.route())

        self.assertIn('The guest Git configuration contains an include: global', reason)
        self.assertIn('include.path', reason)
        self.assertEqual(global_config.readlink(), live_config)
        self.assertEqual(global_config.read_text(), updated)
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), revision)
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())

    def test_guest_refuses_a_system_git_include_before_reset(self) -> None:
        self.use_fixture_checkout()
        self.assert_guest_refuses_git_include('include.path', 'system')

    def test_guest_refuses_a_global_conditional_git_include_before_reset(self) -> None:
        self.use_fixture_checkout()
        self.assert_guest_refuses_git_include('includeIf.gitdir:/never/a/guest/.path', 'global')

    def test_guest_refuses_a_worktree_conditional_git_include_before_reset(self) -> None:
        self.use_fixture_checkout()
        self.assert_guest_refuses_git_include('includeIf.gitdir:/never/a/guest/.path', 'worktree')

    def test_guest_refuses_an_include_after_initializing_an_existing_git_config(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        git = main / '.git'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        bootstrap.mkdir(parents=True)
        _ = (bootstrap / 'old-data').write_text('Keep the earlier bootstrap.')
        config = git / 'config'
        original = '[include]\n\tpath = absent.gitconfig\n'
        _ = config.write_text(original)

        reason = self.not_started(self.route())

        self.assertIn('The guest Git configuration contains an include: local', reason)
        self.assertIn('include.path', reason)
        self.assertEqual(self.git_at(main, 'config', '--local', '--no-includes',
                                     '--get', 'include.path'), 'absent.gitconfig')
        self.assertEqual(self.git_at(main, 'symbolic-ref', 'HEAD'), 'refs/heads/main')
        self.assertTrue((git / 'mac-linux-owned').is_file())
        self.assertEqual(self.git_at(main, 'for-each-ref'), '')
        self.assertFalse((git / 'index').exists())
        self.assertFalse(bootstrap.exists())

    def test_guest_refuses_an_include_in_the_git_template_before_reset(self) -> None:
        self.use_fixture_checkout()
        main = self.guest_home / '.claude'
        git = main / '.git'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        bootstrap.mkdir(parents=True)
        _ = (bootstrap / 'old-data').write_text('Keep the earlier bootstrap.')
        template = self.guest_home / 'git-template'
        template.mkdir()
        _ = (template / 'config').write_text('[includeIf "gitdir:/never/a/guest/"]\n\tpath = absent.gitconfig\n')

        with patch.dict(os.environ, {'FIXTURE_GUEST_GIT_TEMPLATE_DIR': '../git-template'}):
            reason = self.not_started(self.route())

        self.assertIn('The guest Git configuration contains an include: local', reason)
        self.assertIn('includeif.gitdir:/never/a/guest/.path', reason.lower())
        self.assertEqual(self.git_at(main, 'symbolic-ref', 'HEAD'), 'refs/heads/main')
        self.assertTrue((git / 'mac-linux-owned').is_file())
        self.assertEqual(self.git_at(main, 'for-each-ref'), '')
        self.assertFalse((git / 'index').exists())
        self.assertFalse(bootstrap.exists())


if __name__ == '__main__':
    _ = unittest.main()
