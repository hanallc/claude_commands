"""Publishing commits only its file, protects main, and preserves queued Mac pulls."""
from __future__ import annotations

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from functools import cached_property
import io
import json
from pathlib import Path, PurePosixPath
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import cast, final, override
import unittest
from unittest import mock

from scripts.lib import land_main, live_settings, main_publish, main_sync, ssh_command, tune, waiting_rows, zone
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.main_push_lock_test_support import publish_after_contender
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@contextmanager
def pending_rows() -> Generator[list[waiting_rows.WaitingChange]]:
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        rows = list(pending.changes)
        rows.extend(waiting_rows.WaitingChange(stem, key, save.value, "", publish_on_main=False, save_order=save.order)
                    for stem, keys in pending.accepted.items() for key, save in keys.items()
                    if isinstance(save, waiting_rows.AcceptedSave)
                    and not any((row.stem, row.key) == (stem, key) for row in pending.changes))
        yield rows


@final
class PublicationRepository:
    """An isolated main checkout, bare origin, ssh program and queue state."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.checkout = root / "checkout"
        self.origin = root / "origin.git"
        self.config = self.checkout / "config/example.conf"
        self.home = root / "home"
        self.programs = root / "bin"
        self.home.mkdir()
        self.programs.mkdir()
        self.ssh = self.programs / "ssh"
        self.ssh_log = root / "ssh.log"
        _ = self.ssh.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" >> "$SSH_LOG"\n'
            + 'if test -f "$OFFLINE"; then echo "Mac asleep" >&2; exit 255; fi\n'
            + 'printf "rc=0\\n"\n',
        )
        self.ssh.chmod(0o755)
        self.env = {
            **fixture_git_environment(root), "HOME": str(self.home), "CONF_DIR": str(self.config.parent),
            "ZONE_SSH": str(self.ssh), "ZONE_STATE": str(root / "state"),
            "SSH_LOG": str(self.ssh_log), "OFFLINE": str(root / "OFFLINE"),
            "XDG_STATE_HOME": str(root / "xdg"),
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "PATH": str(self.programs) + os.pathsep + os.environ.get("PATH", os.defpath),
        }
        _ = self.git(root, "init", "-q", "--bare", str(self.origin))
        _ = self.git(root, "init", "-q", "-b", "main", str(self.checkout))
        _ = self.git(self.checkout, "config", "user.name", "Publication test")
        _ = self.git(self.checkout, "config", "user.email", "publish@example.invalid")
        _ = self.git(self.checkout, "remote", "add", "origin", str(self.origin))
        self.config.parent.mkdir()
        _ = self.config.write_text("# whole: 1..10\namount=2\n# one of: fast, slow\nmode=fast\n")
        _ = (self.checkout / "other.txt").write_text("original\n")
        _ = self.git(self.checkout, "add", ".")
        _ = self.git(self.checkout, "commit", "-q", "-m", "initial")
        _ = self.git(self.checkout, "push", "-q", "origin", "main")

    def git(self, cwd: Path, *arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=cwd, env=self.env, check=True,
            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        ).stdout.strip()

    def head(self) -> str:
        return self.git(self.checkout, "rev-parse", "HEAD")

    def remote_tip(self) -> str:
        return self.git(self.origin, "rev-parse", "refs/heads/main")

    def mac_pulls(self) -> int:
        """Count the Mac pulls; a live write on the Mac also uses ssh."""
        if not self.ssh_log.exists():
            return 0
        return self.ssh_log.read_text().count("git fetch -q --no-write-fetch-head")

    def change(self, value: str = "3") -> str:
        before = self.config.read_text()
        _ = self.config.write_text(before.replace("amount=2", f"amount={value}"))
        return before


class PublicationTestCase(unittest.TestCase):
    @cached_property
    def repository(self) -> PublicationRepository:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return PublicationRepository(root)


class MainPublishTests(PublicationTestCase):
    def test_aws_page_reader_uses_the_private_notice_route(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (mock.patch.object(platform, 'system', return_value='Linux'),
              mock.patch.dict(os.environ, {'HOME': str(home), 'XDG_STATE_HOME': str(home / 'state')}),
              mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run):
            main_publish.launch_reader('aws-page')
        argv, = cast(tuple[list[str]], run.call_args.args)
        self.assertEqual(argv[0], 'systemd-run')
        self.assertIn(f'--setenv=XDG_STATE_HOME={home / "state"}', argv)
        self.assertEqual(argv[-3:], ['publish', '--quiet', '--notice-route=private'])


    @override
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, self.repository.env, clear=True))

    def test_tune_starts_the_agent_scope_update_in_a_transient_service(self) -> None:
        repo = self.repository
        settings = repo.config.with_name("codex_daemon.conf")
        _ = settings.write_text("# range: 0.5..\nagent_memory.high_gib=6\n")
        scripts = Path(main_publish.__file__).resolve().parents[1]
        _ = shutil.copyfile(scripts.parent / "config/live_settings.conf", repo.config.with_name("live_settings.conf"))
        _ = repo.git(repo.checkout, "add", "config")
        _ = repo.git(repo.checkout, "commit", "-qm", "Add the agent memory settings")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        launcher = repo.programs / "systemd-run"
        record = repo.root / "systemd-run.log"
        _ = launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$SYSTEMD_RUN_LOG"\n'
                                + 'cat "$CONF_DIR/codex_daemon.conf" >> "$SYSTEMD_RUN_LOG"\n')
        launcher.chmod(0o755)
        with (mock.patch.dict(os.environ, {"SYSTEMD_RUN_LOG": str(record)}),
              mock.patch.object(platform, "system", return_value="Linux"),
              redirect_stdout(io.StringIO()) as output):
            status = tune.main(["codex_daemon", "agent_memory.high_gib", "10",
                                "--why", "Set the agent memory limit", "--user-words", "yes"])
        self.assertEqual(status, 0, output.getvalue())
        self.assertIn("started now: the agent scope update", output.getvalue())
        lines = record.read_text().splitlines()
        self.assertEqual(lines[:4], ["--user", "--collect", "--quiet", "--service-type=exec"])
        self.assertEqual(lines[lines.index("--") + 1:],
                         [str(scripts / "lib/py"), str(scripts / "lib/agent_scope.py"), "apply",
                          "# range: 0.5..", "agent_memory.high_gib=10"])

    def test_publish_reports_only_completed_or_failed_hooks(self) -> None:
        repo = self.repository
        for hook, detail in (
                (land_main.HookAbsent(), "origin has it"),
                (land_main.HookSkipped(), "origin has it"),
                (land_main.HookDone(), "origin has it; post-push hook: done"),
                (land_main.HookFailed(9, "retry"), "origin has it; post-push hook: failed (exit 9); rerun: retry")):
            with self.subTest(hook=hook), mock.patch.object(land_main, "land", return_value=land_main.Landed(
                    repo.head(), "main", land_main.AlreadyLanded(), hook)):
                self.assertEqual(main_publish.push(repo.checkout), (True, detail))

    def test_commit_and_push_publish_only_the_named_file_and_preserve_other_staged_work(self) -> None:
        repo = self.repository
        hook = repo.checkout / ".claude/config/post_push.sh"
        hook.parent.mkdir(parents=True)
        _ = hook.write_text('printf "%s\\n" "$LANDED_SHA" >> .git/hook-runs\n')
        before = repo.change()
        _ = (repo.checkout / "other.txt").write_text("unrelated staged work\n")
        _ = repo.git(repo.checkout, "add", "other.txt")
        _ = main_publish.commit(
            repo.checkout, repo.config, "tune(example): amount 2 -> 3\n\nApproved reason\n",
            main_publish.ExistingFile(before), subject_prefix="tune(", unchanged="unchanged",
        )
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         "config/example.conf")
        self.assertEqual(repo.git(repo.checkout, "diff", "--cached", "--name-only"), "other.txt")
        pushed, detail = main_publish.push(repo.checkout)
        self.assertTrue(pushed, detail)
        self.assertIn("post-push hook: done", detail)
        self.assertEqual(repo.remote_tip(), repo.head())
        expected_hooks = [repo.head()]
        self.assertEqual((repo.checkout / ".git/hook-runs").read_text().splitlines(), expected_hooks)

        for pusher in ("python", "shell"):
            with self.subTest(pusher=pusher, holder="another process"):
                row = repo.checkout / "publication-row.txt"
                _ = row.write_text(pusher + "\n")
                _ = repo.git(repo.checkout, "add", "publication-row.txt")
                _ = repo.git(repo.checkout, "commit", "--only", "-m", "tune(example): publication row",
                             "--", "publication-row.txt")
                if pusher == "python":
                    command = [sys.executable, "-c", "from pathlib import Path; from scripts.lib import main_publish; "
                               + "ok, detail = main_publish.push(Path.cwd()); print(detail); raise SystemExit(0 if ok else 1)"]
                else:
                    command = ["bash", str(Path(__file__).resolve().parents[1] / "validate_and_push/push_direct.sh"),
                               "--publish-only", repo.head()]
                _ = publish_after_contender(self, repo.checkout, repo.origin, command, repo.env, cwd=repo.checkout)
                self.assertEqual(repo.remote_tip(), repo.head())
                expected_hooks.append(repo.head())
                self.assertEqual((repo.checkout / ".git/hook-runs").read_text().splitlines(), expected_hooks)

        for handoff in ("explicit", "plain"):
            with self.subTest(pusher="shell entry", holder="the parent process", handoff=handoff):
                child = subprocess.run(
                    [sys.executable, "-c", "from pathlib import Path; import sys; "
                     + "from scripts.lib.main_push_lock_test_support import child_lock_handoff; "
                     + "raise SystemExit(child_lock_handoff(Path(sys.argv[1]), sys.argv[2]))",
                     str(repo.checkout), handoff],
                    cwd=Path(__file__).resolve().parents[2], env=repo.env,
                    capture_output=True, text=True, check=False, timeout=min(TEST_HANG_GUARD_SECS, 15),
                )
                self.assertEqual(child.returncode, 23, child.stdout + child.stderr)

    def test_push_direct_uses_the_supplied_commit_without_reading_head(self) -> None:
        repo = self.repository
        real_git = shutil.which("git")
        if real_git is None:
            self.fail("Git is required for the publication fixture")
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "tune(example): amount 2 -> 3")
        selected = repo.head()
        _ = repo.git(repo.checkout, "commit", "--allow-empty", "-qm", "Unrelated work")
        git = repo.programs / "git"
        _ = git.write_text(
            '#!/bin/sh\nif [ "$#" -eq 2 ] && [ "$1" = rev-parse ] && [ "$2" = HEAD ]; then exit 94; fi\n'
            + f'exec {shlex.quote(real_git)} "$@"\n',
        )
        git.chmod(0o755)
        gh = repo.programs / "gh"
        _ = gh.write_text("#!/bin/sh\nprintf '%s\\n' '123 2026-01-01T00:00:00Z'\n")
        gh.chmod(0o755)
        script = Path(__file__).resolve().parents[1] / "validate_and_push/push_direct.sh"
        environment = {**repo.env, "PUSH_TARGET_BRANCH": "main", "CI_PUSH_REPO": "github.com/fixture/example"}
        command = ["bash", str(script)]
        for arguments in (("--publish-only", selected), ("--follow-published", selected, "pushed")):
            with self.subTest(mode=arguments[0]):
                result = subprocess.run([*command, *arguments], cwd=repo.checkout, env=environment,
                                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(repo.remote_tip(), selected)
                if arguments[0] == "--follow-published":
                    self.assertIn(f"sha:     {selected}", result.stdout.splitlines())

    def test_push_refuses_to_publish_unrelated_local_commits(self) -> None:
        repo = self.repository
        remote = repo.remote_tip()
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "unrelated work")
        pushed, detail = main_publish.push(repo.checkout)
        self.assertFalse(pushed)
        self.assertIn("other commit", detail)
        self.assertEqual(repo.remote_tip(), remote)

    def test_failed_commit_restores_previous_file_contents_and_does_not_push(self) -> None:
        repo = self.repository
        before = repo.change()
        head = repo.head()
        hook = repo.checkout / ".git/hooks/pre-commit"
        _ = hook.write_text("#!/bin/sh\necho fixture-rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaises(main_publish.Refusal):
            _ = main_publish.commit(
                repo.checkout, repo.config, "tune(example): amount 2 -> 3",
                main_publish.ExistingFile(before), subject_prefix="tune(", unchanged="unchanged",
            )
        self.assertEqual(repo.config.read_text(), before)
        self.assertEqual(repo.head(), head)
        self.assertEqual(repo.remote_tip(), head)

    def test_failed_commit_restores_config_when_another_file_commit_moves_head(self) -> None:
        repo = self.repository
        before = repo.change()
        head = repo.head()
        other = repo.checkout / "other.txt"
        _ = other.write_text("concurrent zone change\n")
        real_git = shutil.which("git")
        assert real_git is not None
        lock = repo.checkout / ".git/index.lock"
        self.addCleanup(lock.unlink, missing_ok=True)
        wrapper = repo.programs / "git"
        _ = wrapper.write_text(
            '#!/bin/sh\nset -e\nif [ "$3" = commit ]; then\n'
            + f'  {shlex.quote(real_git)} -C "$2" commit -q --only '
            + '-m "zone(UTC): concurrent change" -- other.txt\n'
            + f'  touch {shlex.quote(str(lock))}\nfi\n'
            + f'exec {shlex.quote(real_git)} "$@"\n',
        )
        wrapper.chmod(0o755)
        errors = io.StringIO()

        with redirect_stderr(errors), self.assertRaisesRegex(main_publish.Refusal, r"index\.lock.*unchanged"):
            _ = main_publish.commit(
                repo.checkout, repo.config, "tune(example): amount 2 -> 3",
                main_publish.ExistingFile(before), subject_prefix="tune(", unchanged="unchanged",
            )

        self.assertNotEqual(repo.head(), head)
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         "other.txt")
        self.assertEqual(repo.git(repo.checkout, "show", "HEAD:other.txt"), "concurrent zone change")
        self.assertEqual(repo.config.read_text(), before)
        self.assertEqual(repo.git(repo.checkout, "diff", "HEAD", "--", str(repo.config)), "")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(repo.remote_tip(), head)

    def test_rerere_failure_after_commit_keeps_the_new_file_and_allows_push(self) -> None:
        repo = self.repository
        before = repo.change()
        changed = repo.config.read_text()
        head = repo.head()
        _ = repo.git(repo.checkout, "config", "rerere.enabled", "true")
        lock = repo.checkout / ".git/MERGE_RR.lock"
        lock.touch()
        errors = io.StringIO()

        with redirect_stderr(errors):
            short_head = main_publish.commit(
                repo.checkout, repo.config, "tune(example): amount 2 -> 3",
                main_publish.ExistingFile(before), subject_prefix="tune(", unchanged="unchanged",
            )

        self.assertNotEqual(repo.head(), head)
        self.assertEqual(short_head, repo.git(repo.checkout, "rev-parse", "--short", "HEAD"))
        self.assertEqual(repo.config.read_text(), changed)
        self.assertEqual(repo.git(repo.checkout, "show", "HEAD:config/example.conf"), changed.strip())
        self.assertEqual(errors.getvalue().splitlines(), [
            f"anomaly: git commit: fatal: Unable to create '{lock}': File exists.; the commit exists",
        ])
        pushed, detail = main_publish.push(repo.checkout)
        self.assertTrue(pushed, detail)
        self.assertEqual(repo.remote_tip(), repo.head())

    def test_push_publishes_mixed_tune_and_zone_commits_in_either_order(self) -> None:
        repo = self.repository
        for subjects in (("tune(example): amount 2 -> 3", "zone(UTC): set with /zone"),
                         ("zone(UTC): set with /zone", "tune(example): amount 3 -> 4")):
            with self.subTest(subjects=subjects):
                for number, subject in enumerate(subjects):
                    _ = (repo.checkout / "other.txt").write_text(f"{number}: {subject}\n")
                    _ = repo.git(repo.checkout, "commit", "-qam", subject)
                    if number == 0:
                        self.assertNotEqual(repo.head(), repo.remote_tip())
                pushed, detail = main_publish.push(repo.checkout)
                self.assertTrue(pushed, detail)
                self.assertEqual(repo.remote_tip(), repo.head())

    def test_push_publishes_a_pending_installed_zone_commit_under_a_tune_commit(self) -> None:
        repo = self.repository
        zone_file = repo.checkout / "config/user_zone.conf"
        _ = zone_file.write_text("zone=America/Curacao\n")
        _ = repo.git(repo.checkout, "add", "config/user_zone.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "user zone: America/Curacao (AST)")
        zone_commit = repo.head()
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "tune(example): amount 2 -> 3")

        pushed, detail = main_publish.push(repo.checkout)

        self.assertTrue(pushed, detail)
        self.assertEqual(repo.remote_tip(), repo.head())
        self.assertEqual(repo.git(repo.origin, "rev-parse", "main^"), zone_commit)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/user_zone.conf"),
                         "zone=America/Curacao")
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))

    def install_stalled_git(self, operation: str) -> None:
        executable = shutil.which("git", path=self.repository.env["PATH"])
        self.assertIsNotNone(executable)
        program = self.repository.programs / "git"
        _ = program.write_text(
            f"#!{sys.executable}\nimport os, sys, threading\n"
            + f"if {operation!r} in sys.argv[1:]:\n"
            + "    print('network started', flush=True)\n"
            + "    print('network stalled', file=sys.stderr, flush=True)\n"
            + f"    threading.Event().wait({TEST_HANG_GUARD_SECS})\n"
            + f"else:\n    os.execv({executable!r}, ['git', *sys.argv[1:]])\n",
        )
        program.chmod(0o755)

    def test_stalled_fetch_refuses_before_merge_and_preserves_both_output_streams(self) -> None:
        repo = self.repository
        before = repo.head(), repo.remote_tip(), repo.config.read_bytes()
        self.install_stalled_git("fetch")
        with self.assertRaises(main_publish.Refusal) as refused:
            main_publish.ready(repo.checkout, fetch_limit=main_publish.CommandTimeLimit(0.25))
        self.assertIn("timed out", str(refused.exception))
        self.assertIn("network started", str(refused.exception))
        self.assertIn("network stalled", str(refused.exception))
        self.assertEqual((repo.head(), repo.remote_tip(), repo.config.read_bytes()), before)

    def test_stalled_push_retains_the_unpublished_commit_for_retry(self) -> None:
        repo = self.repository
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "tune(example): amount 2 -> 3")
        before = repo.head(), repo.remote_tip()
        self.install_stalled_git("push")
        pushed, detail = main_publish.push(repo.checkout, time_limit=main_publish.CommandTimeLimit(0.25))
        self.assertFalse(pushed)
        self.assertIn("timed out", detail)
        self.assertIn("network started", detail)
        self.assertIn("network stalled", detail)
        self.assertEqual((repo.head(), repo.remote_tip()), before)

    def test_ready_refuses_a_checkout_off_main_before_any_publication(self) -> None:
        repo = self.repository
        head = repo.head()
        _ = repo.git(repo.checkout, "switch", "-qc", "work")
        with self.assertRaises(main_publish.Refusal):
            main_publish.ready(repo.checkout)
        self.assertEqual(repo.head(), head)
        self.assertEqual(repo.remote_tip(), head)

    def test_ready_fast_forwards_to_origin_before_a_new_edit(self) -> None:
        repo = self.repository
        clone = repo.root / "second"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(clone))
        _ = repo.git(clone, "config", "user.name", "Other writer")
        _ = repo.git(clone, "config", "user.email", "other@example.invalid")
        _ = (clone / "remote.txt").write_text("remote work\n")
        _ = repo.git(clone, "add", "remote.txt")
        _ = repo.git(clone, "commit", "-qm", "remote work")
        _ = repo.git(clone, "push", "-q", "origin", "main")
        main_publish.ready(repo.checkout)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertEqual((repo.checkout / "remote.txt").read_text(), "remote work\n")

        with self.subTest(change="live configuration"):
            _ = (clone / "config/live_settings.conf").write_text("readers=cloud_gate:aws-page\n")
            _ = (clone / "config/cloud_gate.conf").write_text("enabled=off\n")
            _ = repo.git(clone, "add", "config")
            _ = repo.git(clone, "commit", "-qm", "Change the cloud gate settings")
            _ = repo.git(clone, "push", "-q", "origin", "main")
            tip = repo.remote_tip()

            def launch(reader: str) -> None:
                self.assertEqual(reader, "aws-page")
                self.assertEqual(repo.head(), tip)
                self.assertEqual((repo.checkout / "config/cloud_gate.conf").read_text(), "enabled=off\n")

            with mock.patch.object(main_publish, "launch_reader", create=True, side_effect=launch) as start:
                main_publish.ready(repo.checkout)
            self.assertEqual(repo.head(), tip)
            start.assert_called_once_with("aws-page")

    def test_ready_refuses_a_target_computed_before_claude_sync_advances_head(self) -> None:
        repo = self.repository
        peer = self.other_writer()
        _ = repo.git(peer, "commit", "--allow-empty", "-qm", "First peer commit")
        stale = repo.git(peer, "rev-parse", "HEAD")
        _ = repo.git(peer, "push", "-q", "origin", "main")
        move_to = main_publish.install_live_checkout

        def advance(checkout: Path, target: str, *, fast_forward: bool = False, expected_head: str = "") -> None:
            self.assertEqual(target, stale)
            _ = repo.git(peer, "commit", "--allow-empty", "-qm", "Second peer commit")
            _ = repo.git(peer, "push", "-q", "origin", "main")
            self.assertEqual(main_sync.sync(checkout).state, main_sync.ADVANCED)
            move_to(checkout, target, fast_forward=fast_forward, expected_head=expected_head)

        with mock.patch.object(main_publish, "install_live_checkout", advance):
            with self.assertRaisesRegex(main_publish.Refusal, "HEAD changed while the publisher prepared the move"):
                main_publish.ready(repo.checkout)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertNotEqual(repo.head(), stale)

    def test_ready_keeps_a_waiting_value_live_when_origin_changes_the_same_file(self) -> None:
        repo = self.repository
        clone = self.other_writer()
        path = clone / "config/example.conf"
        _ = path.write_text(path.read_text().replace("mode=fast", "mode=slow"))
        _ = repo.git(clone, "commit", "-qam", "tune(example): mode fast -> slow")
        _ = repo.git(clone, "push", "-q", "origin", "main")
        _ = repo.change()
        main_publish.ready(repo.checkout)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.config.read_text(), "# whole: 1..10\namount=3\n# one of: fast, slow\nmode=slow\n")
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "M config/example.conf")

    def other_writer(self) -> Path:
        repo = self.repository
        clone = repo.root / "other-writer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(clone))
        _ = repo.git(clone, "config", "user.name", "Other writer")
        _ = repo.git(clone, "config", "user.email", "other@example.invalid")
        return clone

    def advance_origin(self, clone: Path) -> str:
        repo = self.repository
        _ = (clone / "remote.txt").write_text("another writer's work\n")
        _ = repo.git(clone, "add", "remote.txt")
        _ = repo.git(clone, "commit", "-qm", "another writer's work")
        _ = repo.git(clone, "push", "-q", "origin", "main")
        return repo.remote_tip()

    def retry_tune(self) -> subprocess.CompletedProcess[str]:
        repo = self.repository
        return subprocess.run(
            [sys.executable, str(Path(__file__).with_name("tune.py")),
             "example", "amount", "3", "--why", "Approved capacity", "--user-words", "yes set 3"],
            cwd=repo.checkout, env=repo.env, capture_output=True, text=True,
            check=False, timeout=TEST_HANG_GUARD_SECS,
        )

    def publish(self) -> subprocess.CompletedProcess[str]:
        """Publish the waiting rows the way the next merge or the notes timer does after a Save."""
        with mock.patch.dict(os.environ, self.repository.env, clear=True):
            try:
                lines = live_settings.publish(self.repository.checkout, wait=True) or []
            except (main_publish.Refusal, OSError) as error:
                return subprocess.CompletedProcess(["publish"], 2, "", f"publish: {' '.join(str(error).split())}\n")
        return subprocess.CompletedProcess(["publish"], 0, "".join(f"{line}\n" for line in lines), "")

    def rejected_tune(self) -> str:
        repo = self.repository
        hook = repo.origin / "hooks/pre-receive"
        _ = hook.write_text("#!/bin/sh\necho fixture-rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        saved = self.retry_tune()
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        first = self.publish()
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertIn("not pushed", first.stderr)
        self.assertIn("amount=3", repo.config.read_text())
        self.assertNotEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.mac_pulls(), 0)
        hook.unlink()
        return repo.git(repo.checkout, "log", "-1", "--format=%B")

    def test_same_value_retry_rebases_a_rejected_tune_after_another_writer_pushes(self) -> None:
        repo = self.repository
        approval = self.rejected_tune()
        advanced = self.advance_origin(self.other_writer())

        repeated = self.retry_tune()

        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(repeated.stdout, "already amount=3\n")
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.git(repo.checkout, "rev-parse", "HEAD^"), advanced)
        self.assertEqual(repo.git(repo.checkout, "rev-list", "--count", f"{advanced}..HEAD"), "1")
        self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%B"), approval)
        self.assertIn("User-Approved: yes set 3", approval)
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual((repo.checkout / "remote.txt").read_text(), "another writer's work\n")
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())
        head = repo.head()
        again = self.retry_tune()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(again.stdout, "already amount=3\n")
        self.assertEqual((repo.head(), repo.remote_tip()), (head, head))

    def test_same_value_retry_drops_a_rejected_change_already_published_by_another_writer(self) -> None:
        repo = self.repository
        _ = self.rejected_tune()
        clone = self.other_writer()
        config = clone / "config/example.conf"
        _ = config.write_text(config.read_text().replace("amount=2", "amount=3"))
        _ = shutil.copyfile(repo.checkout / waiting_rows.ORDER_PATH, clone / waiting_rows.ORDER_PATH)
        _ = repo.git(clone, "add", "config/example.conf", waiting_rows.ORDER_PATH)
        _ = repo.git(clone, "commit", "-qm", "approved value from another writer")
        advanced = self.advance_origin(clone)
        count = repo.git(repo.origin, "rev-list", "--count", "main")

        repeated = self.retry_tune()

        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(repeated.stdout, "already amount=3\n")
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual((repo.head(), repo.remote_tip()), (advanced, advanced))
        self.assertEqual(repo.git(repo.checkout, "rev-list", "--count", "HEAD"), count)
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())

    def test_same_value_retry_publishes_only_the_order_when_the_peer_commits_the_value(self) -> None:
        repo = self.repository
        _ = self.rejected_tune()
        clone = self.other_writer()
        config = clone / "config/example.conf"
        _ = config.write_text(config.read_text().replace("amount=2", "amount=3"))
        _ = repo.git(clone, "commit", "-qam", "approved value from another writer")
        advanced = self.advance_origin(clone)

        repeated = self.retry_tune()

        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(repeated.stdout, "already amount=3\n")
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.git(repo.checkout, "rev-parse", "HEAD^"), advanced)
        self.assertEqual(repo.git(repo.checkout, "diff", "--name-only", advanced, "HEAD"), waiting_rows.ORDER_PATH)
        self.assertEqual(waiting_rows.published_orders(repo.checkout, "HEAD"), {"example": {"amount": 1}})
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")

    def test_ready_rebases_tune_zone_and_installed_zone_commits_in_order(self) -> None:
        repo = self.repository
        subjects = ("tune(example): amount 2 -> 3", "zone(UTC): approved zone", "user zone: UTC (UTC)")
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", subjects[0])
        for name, subject in zip(("zone.txt", "installed-zone.txt"), subjects[1:]):
            _ = (repo.checkout / name).write_text(subject + "\n")
            _ = repo.git(repo.checkout, "add", name)
            _ = repo.git(repo.checkout, "commit", "-qm", subject)
        tree = repo.git(repo.checkout, "rev-parse", "HEAD^{tree}")
        advanced = self.advance_origin(self.other_writer())

        main_publish.ready(repo.checkout)

        self.assertEqual(repo.git(repo.checkout, "log", "--reverse", "--format=%s", f"{advanced}..HEAD"),
                         "\n".join(subjects))
        self.assertEqual(repo.git(repo.checkout, "diff", "--name-only", tree, "HEAD"), "remote.txt")
        pushed, detail = main_publish.push(repo.checkout)
        self.assertTrue(pushed, detail)
        self.assertEqual(repo.head(), repo.remote_tip())

    def test_ready_refuses_an_unrelated_commit_when_main_is_only_ahead_of_origin(self) -> None:
        repo = self.repository
        remote = repo.remote_tip()
        _ = (repo.checkout / "other.txt").write_text("unpublished feature\n")
        subject = "keep this unpublished feature"
        _ = repo.git(repo.checkout, "commit", "-qam", subject)
        rejected = repo.head()
        short_id = repo.git(repo.checkout, "rev-parse", "--short", "HEAD")
        self.assertEqual(repo.git(repo.checkout, "rev-parse", "HEAD^"), remote)
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")

        with self.assertRaises(main_publish.Refusal) as refused:
            main_publish.ready(repo.checkout)

        message = str(refused.exception)
        self.assertIn(short_id, message)
        self.assertIn(subject, message)
        self.assertEqual(len(message.splitlines()), 1)
        self.assertEqual(repo.head(), rejected)
        self.assertEqual(repo.remote_tip(), remote)
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
        self.assertEqual((repo.checkout / "other.txt").read_text(), "unpublished feature\n")

    def test_ready_names_an_unrelated_commit_and_preserves_main_when_origin_diverges(self) -> None:
        repo = self.repository
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "tune(example): amount 2 -> 3")
        _ = (repo.checkout / "other.txt").write_text("local work\n")
        subject = "keep this unpublished feature"
        _ = repo.git(repo.checkout, "commit", "-qam", subject)
        rejected = repo.head()
        advanced = self.advance_origin(self.other_writer())
        before = repo.head(), repo.config.read_bytes(), repo.git(repo.checkout, "status", "--porcelain=v1")

        with self.assertRaises(main_publish.Refusal) as refused:
            main_publish.ready(repo.checkout)

        message = str(refused.exception)
        self.assertIn(subject, message)
        self.assertIn(rejected[:7], message)
        self.assertEqual(len(message.splitlines()), 1)
        self.assertEqual((repo.head(), repo.config.read_bytes(),
                          repo.git(repo.checkout, "status", "--porcelain=v1")), before)
        self.assertEqual(repo.remote_tip(), advanced)
        self.assertEqual((repo.checkout / "other.txt").read_text(), "local work\n")

    def test_ready_names_a_conflicting_commit_and_restores_main_after_partial_rebase(self) -> None:
        repo = self.repository
        zone = repo.checkout / "zone.txt"
        _ = zone.write_text("UTC\n")
        _ = repo.git(repo.checkout, "add", "zone.txt")
        _ = repo.git(repo.checkout, "commit", "-qm", "zone(UTC): approved zone")
        _ = repo.change()
        subject = "tune(example): amount 2 -> 3"
        _ = repo.git(repo.checkout, "commit", "-qam", subject)
        rejected = repo.head()
        clone = self.other_writer()
        config = clone / "config/example.conf"
        _ = config.write_text(config.read_text().replace("amount=2", "amount=4"))
        _ = repo.git(clone, "commit", "-qam", "conflicting capacity")
        _ = repo.git(clone, "push", "-q", "origin", "main")
        advanced = repo.remote_tip()
        before = repo.head(), repo.git(repo.checkout, "rev-parse", "HEAD^{tree}"), repo.config.read_bytes()

        with self.assertRaises(main_publish.Refusal) as refused:
            main_publish.ready(repo.checkout)

        message = str(refused.exception)
        self.assertIn("conflict", message)
        self.assertIn(subject, message)
        self.assertIn(rejected[:7], message)
        self.assertIn("config/example.conf", message)
        self.assertEqual(len(message.splitlines()), 1)
        self.assertEqual((repo.head(), repo.git(repo.checkout, "rev-parse", "HEAD^{tree}"),
                          repo.config.read_bytes()), before)
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
        self.assertEqual(repo.git(repo.checkout, "branch", "--show-current"), "main")
        self.assertEqual(zone.read_text(), "UTC\n")
        self.assertEqual(repo.remote_tip(), advanced)
        for name in ("rebase-merge", "rebase-apply"):
            self.assertFalse((repo.checkout / ".git" / name).exists())

    def test_mac_pull_uses_the_callers_ssh_and_reports_an_asleep_mac(self) -> None:
        repo = self.repository
        self.assertIsInstance(main_publish.pull_mac(repo.checkout, ssh_program=str(repo.ssh)), main_publish.MacPulled)
        arguments = repo.ssh_log.read_text()
        self.assertIn("mac\n", arguments)
        self.assertIn(f"tip=$(git ls-remote natedev:{shlex.quote(str(repo.checkout))} refs/heads/main | cut -f1)", arguments)
        self.assertIn(f"git fetch -q --no-write-fetch-head natedev:{shlex.quote(str(repo.checkout))} main", arguments)
        self.assertIn('git merge -q --ff-only "$tip"', arguments)
        _ = (repo.root / "OFFLINE").write_text("")
        outcome = main_publish.pull_mac(repo.checkout, ssh_program=str(repo.ssh))
        self.assertIsInstance(outcome, main_publish.MacPullFailed)
        if not isinstance(outcome, main_publish.MacPullFailed):
            self.fail("an asleep Mac did not return a failure reason")
        self.assertIn("Mac asleep", outcome.reason)

        mac = repo.root / "Mac checkout"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        fetch_head = mac / ".git/FETCH_HEAD"
        previous_tip = repo.head()
        fetch_text = f"{previous_tip}\t\tfirst fetch\n{previous_tip}\t\tsecond fetch\n"
        _ = fetch_head.write_text(fetch_text)
        refs = repo.git(mac, "show-ref")
        _ = repo.change()
        _ = repo.git(repo.checkout, "commit", "-qam", "approve production main")
        approved = repo.head()
        _ = repo.git(repo.checkout, "push", "origin", approved + ":refs/heads/main")
        _ = (repo.checkout / "other.txt").write_text("later change\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "advance local main")
        _ = (repo.root / "OFFLINE").unlink()
        _ = repo.ssh.write_text('#!/bin/sh\nfor command do :; done\nexec sh -c "$command"\n')
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.file://.insteadOf",
                                          "GIT_CONFIG_VALUE_0": "natedev:"}):
            with self.subTest(attempt="retry an offline production pull"):
                mac_path = PurePosixPath(str(mac))
                settings_pull = main_publish.MacCheckoutPull(mac_path, repo.checkout)
                main_publish.queue_pull_only("settings", "Mac asleep", pulls=(settings_pull,))
                pull = main_publish.ProductionMacPull(mac_path, repo.checkout, approved)
                main_publish.queue_pull_only("production", "Mac asleep", pulls=(pull,))
                main_publish.clear_pull_only(mac_path)
                result = zone.drain(repo.checkout, pulled=mac_path)
                self.assertIn("took the production change", " ".join(result))
                self.assertEqual(repo.git(mac, "rev-parse", "HEAD"), approved)
                self.assertEqual(fetch_head.read_text(), fetch_text)
                self.assertIsInstance(main_publish.read_queue(), main_publish.NoPendingMacPull)
            for attempt in ("first pull", "repeat pull"):
                with self.subTest(attempt=attempt):
                    pulled = main_publish.pull_mac(repo.checkout, ssh_program=str(repo.ssh), mac=PurePosixPath(str(mac)))
                    self.assertIsInstance(pulled, main_publish.MacPulled)
                    self.assertEqual(repo.git(mac, "rev-parse", "HEAD"), repo.head())
                    self.assertEqual(fetch_head.read_text(), fetch_text)
                    self.assertEqual(repo.git(mac, "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes"),
                                     "\n".join(line for line in refs.splitlines() if " refs/remotes/" in line))

    def test_remote_git_failure_returns_a_named_failure_after_a_successful_ssh_connection(self) -> None:
        repo = self.repository
        for answer in ("rc=1\\n", "diagnostic\\rrc=0\\n", "rc=0\\nunexpected output\\n"):
            with self.subTest(answer=answer):
                _ = repo.ssh.write_text(f'#!/bin/sh\necho "pull refused" >&2\nprintf "{answer}"\n')
                outcome = main_publish.pull_mac(repo.checkout, ssh_program=str(repo.ssh))
                self.assertIsInstance(outcome, main_publish.MacPullFailed)
                if not isinstance(outcome, main_publish.MacPullFailed):
                    self.fail("a failed remote Git pull was treated as a completed pull")
                self.assertIn("pull refused", outcome.reason)

    def test_stalled_mac_pull_returns_a_failure_with_both_output_streams(self) -> None:
        repo = self.repository
        _ = repo.ssh.write_text(
            f"#!{sys.executable}\nimport sys, threading\n"
            + "print('connection made', flush=True)\n"
            + "print('pull stalled', file=sys.stderr, flush=True)\n"
            + f"threading.Event().wait({TEST_HANG_GUARD_SECS})\n",
        )
        outcome = main_publish.pull_mac(repo.checkout, ssh_program=str(repo.ssh),
                                        time_limit=main_publish.CommandTimeLimit(0.25))
        self.assertIsInstance(outcome, main_publish.MacPullFailed)
        if not isinstance(outcome, main_publish.MacPullFailed):
            self.fail("a stalled Mac pull did not return a failure")
        self.assertIn("timed out", outcome.reason)
        self.assertIn("connection made", outcome.reason)
        self.assertIn("pull stalled", outcome.reason)

    def test_a_record_command_says_if_natedev_did_not_get_it(self) -> None:
        unknown = "The result is not known. Read the record before you repeat the command."
        refused = "ssh: connect to host natedev port 22: Connection timed out"
        lost = "client_loop: send disconnect: Broken pipe"
        with tempfile.TemporaryDirectory() as folder:
            calls, fake = Path(folder, "calls"), Path(folder, "ssh")
            for error, words in ((refused, "Nothing was sent."), (lost, unknown)):
                with self.subTest(error=error):
                    calls.unlink(missing_ok=True)
                    _ = fake.write_text('#!/bin/sh\n' + f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
                                        + f'echo {shlex.quote(error)} >&2\nexit 255\n')
                    fake.chmod(0o700)
                    shown = io.StringIO()
                    with redirect_stderr(shown):
                        code = ssh_command.forward("production/the_list.py", ["show"], label="the_list",
                                                   ssh_program=str(fake), record=True)
                    self.assertEqual((code, shown.getvalue()), (255, f"the_list: natedev: {error}. {words}\n"))
                    sent = calls.read_text().splitlines()
                    self.assertEqual(len(sent), 1)
                    self.assertIn("ConnectTimeout=", sent[0])

    def test_queue_survives_a_new_process_and_uses_the_existing_zone_state_path(self) -> None:
        repo = self.repository
        change = main_publish.PendingMacPull("example.amount=3", "approved change", "2026-11-01", "Mac asleep")
        main_publish.queue(change)
        queue_path = repo.root / "state/mac.json"
        self.assertEqual(main_publish.queue_path(), queue_path)
        self.assertEqual(main_publish.read_queue(), change)
        result = subprocess.run(
            [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", "from scripts.lib import main_publish; "
             + "value = main_publish.read_queue(); print(value)"],
            cwd=Path(__file__).resolve().parents[2], env=repo.env,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("example.amount=3", result.stdout)
        self.assertIn("approved change", result.stdout)
        self.assertIn("Mac asleep", result.stdout)
        with self.subTest(queue="zone notice"):
            main_publish.queue_pull_only("example.amount", "still asleep")
            waiting = main_publish.PendingMacPull(change.label, change.text, change.since, "still asleep")
            self.assertEqual(main_publish.read_queue(), waiting)
            main_publish.clear_pull_only()
            waiting = main_publish.PendingMacPull(waiting.label, waiting.text, waiting.since, waiting.reason, ())
            self.assertEqual(main_publish.read_queue(), waiting)
        with self.subTest(queue="pull only"):
            queue_path.unlink()
            main_publish.queue_pull_only("example.amount", "Mac asleep")
            pending = main_publish.read_queue()
            self.assertIsInstance(pending, main_publish.PendingMacPull)
            assert isinstance(pending, main_publish.PendingMacPull)
            self.assertEqual((pending.label, pending.text, pending.reason), ("example.amount", "", "Mac asleep"))
            main_publish.clear_pull_only()
            self.assertIsInstance(main_publish.read_queue(), main_publish.NoPendingMacPull)

        older = repo.head()
        _ = (repo.checkout / "other.txt").write_text("newer\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "newer publication")
        newer = repo.head()
        _ = repo.git(repo.checkout, "push", "origin", "main")
        mac = PurePosixPath("~/production")
        old_pull = main_publish.ProductionMacPull(mac, repo.checkout, older)
        new_pull = main_publish.ProductionMacPull(mac, repo.checkout, newer)
        original_read = main_publish.queue_bytes

        for action in ("competing writes", "clear during newer write"):
            with self.subTest(queue=action):
                main_publish.queue_pull_only("older", "Mac asleep", pulls=(old_pull,))
                reads = 0
                newer_writes = False

                def read_with_competitor(path: Path) -> bytes:
                    nonlocal reads, newer_writes
                    content = original_read(path)
                    if newer_writes:
                        return content
                    reads += 1
                    if reads == 1:
                        newer_writes = True
                        try:
                            main_publish.queue_pull_only("newer", "Mac asleep", pulls=(new_pull,))
                        finally:
                            newer_writes = False
                    if reads == 2:
                        with path.with_suffix(".lock").open("a") as contender:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return content

                with mock.patch.object(main_publish, "queue_bytes", side_effect=read_with_competitor):
                    if action == "competing writes":
                        main_publish.queue_pull_only("older", "Retry", pulls=(old_pull,))
                    else:
                        main_publish.clear_mac_pull(old_pull)
                self.assertGreaterEqual(reads, 3)
                pending = main_publish.read_queue()
                assert isinstance(pending, main_publish.PendingMacPull)
                self.assertEqual(pending.pulls, (new_pull,))
                main_publish.clear_mac_pull(new_pull)

        with self.subTest(queue="legacy pull with a zone notice"):
            _ = queue_path.write_text(json.dumps({
                "zone": "America/New_York", "text": "A waiting zone notice", "since": "2026-11-01",
                "reason": "Mac asleep", "pulls": [
                    {"mac": "~/.claude", "source": str(repo.checkout)},
                    {"mac": str(mac), "source": str(repo.checkout), "kind": "production", "sha": newer},
                ],
            }))
            result = zone.drain(repo.checkout, pulled=None)
            self.assertIn("record the published commit", " ".join(result))
            ssh_calls = repo.ssh_log.read_text()
            self.assertEqual(ssh_calls.splitlines().count("mac"), 1)
            self.assertIn(f"cd {main_publish.remote_path(mac)}", ssh_calls)
            self.assertIn(newer, ssh_calls)
            self.assertNotIn("broadcast.py", ssh_calls)
            pending = main_publish.read_queue()
            self.assertIsInstance(pending, main_publish.PendingMacPull)
            assert isinstance(pending, main_publish.PendingMacPull)
            self.assertEqual(pending.text, "A waiting zone notice")
            self.assertEqual(pending.pulls, (main_publish.MacPullAwaitingPublication(
                main_publish.DEFAULT_MAC_CHECKOUT, repo.checkout),))


if __name__ == "__main__":
    _ = unittest.main()
