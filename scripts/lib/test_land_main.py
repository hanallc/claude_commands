"""Land commits and retry hooks against a private local origin."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, redirect_stderr
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import sys
from typing import cast, override
from unittest import mock
import unittest

from scripts.lib import finished_output, land_main, main_push_lock, output_sweep_request, testing_marker, unit_runs
from scripts.lib.rerun_test_support import SCRIPTS, ScriptRepositoryTestCase
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import behavior_check
from scripts.worktree import worktree_records


class LandMainTests(ScriptRepositoryTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.seed()
        self.environment.update(TEST_HOOK_LOG=str(self.root / "hook-runs"),
                                TEST_HOOK_FAIL=str(self.root / "hook-fails"),
                                SHOWRUNNER_STATE_DIR=str(self.root / "showrunner"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment, clear=True)))

    def next_commit(self, text: str = "next\n") -> str:
        _ = self.write(self.repo / "seed.txt", text)
        _ = self.git("commit", "-am", text.strip())
        return self.git("rev-parse", "HEAD").stdout.strip()

    def install_hook(self) -> None:
        _ = self.write(self.repo / ".claude/config/post_push.sh", '''#!/bin/bash
set -eu
printf '%s|%s|%s\n' "$PWD" "$LANDED_SHA" "$LANDED_BRANCH" >> "$TEST_HOOK_LOG"
if [ -f "$TEST_HOOK_FAIL" ]; then exit 9; fi
''')

    def hook_runs(self) -> list[str]:
        path = Path(self.environment["TEST_HOOK_LOG"])
        return path.read_text().splitlines() if path.exists() else []

    def completion(self) -> Path:
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        return Path(common) / "post-push-completed"

    @contextmanager
    def private_hook_folder(self) -> Generator[None]:
        """Make each hook checkout in a private build root with private folder rules."""
        from scripts.buildlog.store import host_name
        from scripts.lib.build_copies_test_support import write_private_build_roots

        config = config_environment(self.root / "config")
        write_private_build_roots(Path(config["CONF_DIR"]) / "build_folders.conf", self.root, host_name())
        managed = self.root / "build"
        managed.mkdir(parents=True, exist_ok=True)
        with (mock.patch.dict(os.environ, config),
              mock.patch.object(tempfile, "gettempdir", return_value=str(managed))):
            yield

    def test_exact_hook_checkout_keeps_its_prefix_until_cleanup(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        commit = self.git("rev-parse", "HEAD").stdout.strip()
        with self.private_hook_folder():
            with land_main.exact_hook_checkout(self.repo, commit) as exact:
                require_prefix_before_legacy(exact)
                self.assertEqual(self.git("-C", str(exact), "rev-parse", "HEAD").stdout.strip(), commit)
            self.assertFalse(exact.exists())

    def registered_worktrees(self) -> int:
        return self.git("worktree", "list", "--porcelain").stdout.count("worktree ")

    def replace_with_work(self, exact: Path) -> None:
        _ = exact.rename(self.root / "retired")
        exact.mkdir()
        _ = (exact / "work").write_text("kept\n")

    def hook_that_loses_its_checkout(self, status: int) -> str:
        _ = self.write(self.repo / land_main.HOOK_PATH,
                       f'mv "$PWD" {shlex.quote(str(self.root / "retired"))}\nmkdir "$PWD"\nexit {status}\n')
        _ = self.git("add", land_main.HOOK_PATH)
        commit = self.next_commit()
        _ = self.git("push", "origin", "main")
        return commit

    def test_exact_hook_checkout_keeps_a_checkout_that_replaced_it(self) -> None:
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        with (self.private_hook_folder(), redirect_stderr(io.StringIO()) as errors,
              land_main.exact_hook_checkout(self.repo, commit) as exact):
            _ = shutil.copy2(exact / ".git", self.root / "entry")
            self.replace_with_work(exact)
            _ = shutil.copy2(self.root / "entry", exact / ".git")
        self.assertEqual((exact / "work").read_text(), "kept\n")
        self.assertRegex(errors.getvalue(), f"^land_main: kept {re.escape(str(exact))}: .*the removal folder changed.*\n$")

    def test_exact_hook_checkout_leaves_no_folder_when_git_makes_no_checkout(self) -> None:
        with (self.private_hook_folder(), self.assertRaises(land_main.LandError),
              land_main.exact_hook_checkout(self.repo, "0" * 40)):
            self.fail("Git made a checkout of an absent commit")
        self.assertEqual(list((self.root / "build").glob("promotion-hook-*")), [])

    def test_exact_hook_checkout_removes_many_and_read_only_files(self) -> None:
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        with self.private_hook_folder(), land_main.exact_hook_checkout(self.repo, commit) as exact:
            output = exact / "output/nested"
            output.mkdir(parents=True)
            for number in range(500):
                (output / str(number)).touch(mode=0o400)
            (output / "outside").symlink_to(self.repo)
            output.chmod(0o500)
            output.parent.chmod(0)
        self.assertFalse(exact.parent.exists())
        self.assertEqual(self.registered_worktrees(), 1)
        self.assertTrue((self.repo / "seed.txt").is_file())

    def test_exact_hook_checkout_keeps_the_body_error_first(self) -> None:
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        with (self.private_hook_folder(), redirect_stderr(io.StringIO()) as errors,
              self.assertRaisesRegex(ValueError, "body failed"),
              land_main.exact_hook_checkout(self.repo, commit) as exact):
            self.replace_with_work(exact)
            raise ValueError("body failed")
        self.assertIn(f"land_main: kept {exact}: ", errors.getvalue())

    def test_a_failed_hook_stays_the_result_when_the_checkout_removal_fails(self) -> None:
        commit = self.hook_that_loses_its_checkout(9)
        with self.private_hook_folder(), redirect_stderr(io.StringIO()) as errors:
            result = land_main.retry_hook(self.repo, commit, "main", "")
        assert isinstance(result, land_main.HookFailed), result
        self.assertEqual(result.exit_code, 9)
        self.assertIn("land_main: kept ", errors.getvalue())

    def test_a_successful_hook_stays_the_result_when_the_checkout_removal_fails(self) -> None:
        commit = self.hook_that_loses_its_checkout(0)
        with self.private_hook_folder(), redirect_stderr(io.StringIO()) as errors:
            result = land_main.retry_hook(self.repo, commit, "main", "")
        self.assertIsInstance(result, land_main.HookDone)
        self.assertIn("land_main: kept ", errors.getvalue())

    def test_fetches_the_symbolic_remote_head_without_updating_local_refs(self) -> None:
        writer = self.root / "writer"
        _ = self.git("clone", str(self.remote), str(writer))
        _ = self.git("-C", str(writer), "switch", "-c", "trunk", "origin/main")
        _ = self.git("-C", str(writer), "commit", "--allow-empty", "-m", "Publish trunk.")
        commit = self.git("-C", str(writer), "rev-parse", "HEAD").stdout.strip()
        _ = self.git("-C", str(writer), "push", "origin", "trunk")
        _ = self.git("-C", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/trunk")
        old_head = self.run_in_repo("git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if old_head.returncode == 0:
            _ = self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        fetch_head = self.write(self.repo / ".git/FETCH_HEAD", "saved fetch state\n")
        columns = ("--format=%(refname) %(objectname) %(symref)",)
        refs = self.git("for-each-ref", *columns).stdout
        self.assertNotEqual(self.run_in_repo("git", "cat-file", "-e", commit).returncode, 0)

        tip = land_main.remote_branch_tip(self.repo, "origin", land_main.RemoteDefaultBranch.HEAD,
                                         time_limit=land_main.CommandTimeLimit(10))

        self.assertEqual((tip.branch, tip.commit), ("trunk", commit))
        self.assertEqual(self.git("cat-file", "-t", commit).stdout.strip(), "commit")
        self.assertEqual(self.git("for-each-ref", *columns).stdout, refs)
        self.assertEqual(fetch_head.read_text(), "saved fetch state\n")

    def test_uses_the_advertised_local_commit_when_fetch_would_fail(self) -> None:
        local = self.git("rev-parse", "HEAD").stdout.strip()
        self.fail_git("-C", str(self.repo), "-c", "remote.origin.followRemoteHEAD=never", "fetch")

        self.assertEqual(land_main.remote_branch_commit(self.repo, "origin", "main"), local)

    def test_push_runs_the_hook_from_the_checkout_root_with_the_full_commit(self) -> None:
        self.install_hook()
        expected: list[str] = []
        for branch in ("main", "trunk"):
            with self.subTest(branch=branch):
                if branch != "main":
                    _ = self.git("push", "origin", "HEAD:refs/heads/trunk")
                    _ = self.git("--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/trunk")
                commit = self.next_commit(branch + "\n")
                nested = self.write(self.repo / "nested/fixture", "fixture\n").parent
                result = land_main.land(nested, commit[:10], branch)
                self.assertIsInstance(result.push, land_main.Pushed)
                self.assertIsInstance(result.hook, land_main.HookDone)
                self.assertEqual((result.commit, result.branch), (commit, branch))
                self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{branch}").stdout.split()[0], commit)
                expected.append(f"{self.repo}|{commit}|{branch}")
                self.assertEqual(self.hook_runs(), expected)
                self.assertEqual(self.completion().read_text(), commit + "\n")

        with self.subTest(branch="main", public_item="waiting for approval"):
            main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main").stdout.strip()
            _ = self.write(self.repo / "crates/sample/Cargo.toml", '[package]\nname = "sample"\n')
            _ = self.write(self.repo / "crates/sample/src/lib.rs", "pub fn waiting() {}\n")
            _ = self.git("add", "crates/sample")
            commit = self.next_commit("add a public name\n")
            _ = self.git("remote", "set-url", "origin", "ssh://git@github.com/hanallc/hana.git")
            ssh = self.stub("hana-ssh", f'''import os, shlex, sys
host, command = sys.argv[1:]
program, repository = shlex.split(command)
if host != "git@github.com" or repository != "/hanallc/hana.git" or program not in (
    "git-upload-pack", "git-receive-pack",
):
    raise SystemExit("unexpected SSH command")
os.execvp(program, [program, {str(self.remote)!r}])
''')
            review_root = self.root / "reviews"
            with mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": shlex.quote(str(ssh)), "GIT_SSH_VARIANT": "simple",
                                              "REVIEW_LINKS_ROOT": str(review_root)}):
                with self.assertRaisesRegex(land_main.LandError, "sample crates/sample/src/lib.rs fn waiting"):
                    _ = land_main.land(self.repo, commit, install_checkout=lambda: self.fail("checkout installed"))
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main").stdout.strip(), main)
            self.assertEqual(self.hook_runs(), expected)

    @contextmanager
    def capture_sweep_submissions(self, *, exit_status: int = 0) -> Generator[list[list[str]]]:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        submissions: list[list[str]] = []

        def submit_or_run(argv: list[str], **keywords: object) -> subprocess.CompletedProcess[str]:
            if argv[0] != "systemd-run":
                return run(argv, **keywords)
            submissions.append(argv)
            if exit_status:
                raise subprocess.CalledProcessError(exit_status, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        # The fake subprocess.run records the call, so the live-start refusal does not apply here.
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(output_sweep_request, "refuse_live_submit_in_test"),
              mock.patch.object(subprocess, "run", side_effect=submit_or_run)):
            yield submissions

    def test_a_test_run_never_starts_the_real_detached_submit(self) -> None:
        real = "/run/current-system/sw/bin/systemd-run"
        live = Path("/home/fixture/.claude")
        marked = self.root / "marked"
        cases = ((marked, live, real, True), (None, live, real, False), (marked, live, str(marked / "bin/systemd-run"), False),
                 (None, Path("/build/test-runs/unit/1/repo"), real, True),
                 (None, Path("/build/gate-test-runs/unit/1/repo"), real, True),
                 (None, Path("/build/test-runs/unit/1/repo"), "/build/test-runs/unit/1/bin/systemd-run", False),
                 (marked, live, None, True))
        for marker, repository, program, refused in cases:
            with self.subTest(marker=marker, repository=repository, program=program), ExitStack() as stack:
                _ = stack.enter_context(mock.patch.object(testing_marker, "active_test_run_folder", return_value=marker))
                _ = stack.enter_context(mock.patch.object(sys, "platform", "linux"))
                _ = stack.enter_context(mock.patch("shutil.which", return_value=program))
                if refused:
                    with self.assertRaisesRegex(output_sweep_request.LiveSubmitInTest, "starts no real detached"):
                        output_sweep_request.refuse_live_submit_in_test(repository)
                else:
                    output_sweep_request.refuse_live_submit_in_test(repository)

    def test_a_refused_test_submit_starts_nothing_and_says_why(self) -> None:
        commit = self.next_commit()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        started: list[list[str]] = []

        def record(argv: list[str], **keywords: object) -> subprocess.CompletedProcess[str]:
            if argv[0] == "systemd-run":
                started.append(argv)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return run(argv, **keywords)

        with (testing_marker.mark_test_run_folder(self.root),
              mock.patch.object(worktree_records, "main_checkout_path", return_value=self.repo),
              mock.patch.object(sys, "platform", "linux"),
              mock.patch("shutil.which", return_value="/run/current-system/sw/bin/systemd-run"),
              mock.patch.object(subprocess, "run", side_effect=record),
              redirect_stderr(io.StringIO()) as errors):
            _ = land_main.push_to_origin(self.repo, f"{commit}:refs/heads/main", land_main.checked_git)
        self.assertEqual(started, [])
        self.assertIn("a test run starts no real detached sweep", errors.getvalue())

    def tips_landed_submission(self) -> list[str]:
        return ["systemd-run", "--user", "--collect", "--no-block", "--quiet", f"--working-directory={self.repo}", "--",
                sys.executable, "-u", str(SCRIPTS / "worktree/tips.py"), "landed"]

    def sweep_submission(self, *branches: str) -> list[str]:
        return ["systemd-run", "--user", "--collect", "--no-block", "--quiet", "--",
                sys.executable, "-u", str(SCRIPTS / "lint/sweep.py"), "--unused-folders", "--repo", str(self.repo),
                *(f"--branch={branch}" for branch in branches)]

    def linked_worktree(self, branch: str, commit: str) -> Path:
        linked = self.root / f"linked-{branch}"
        _ = self.git("worktree", "add", "-b", branch, str(linked), commit)
        return linked

    def push_and_capture(self, commit: str) -> tuple[list[list[str]], str]:
        with (mock.patch.object(worktree_records, "main_checkout_path", return_value=self.repo),
              self.capture_sweep_submissions() as submissions, redirect_stderr(io.StringIO()) as errors):
            _ = land_main.push_to_origin(self.repo, f"{commit}:refs/heads/main", land_main.checked_git)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], commit)
        return submissions, errors.getvalue()

    def test_one_push_of_two_merged_branches_submits_one_sweep_of_both(self) -> None:
        _ = self.linked_worktree("earlier", self.git("rev-parse", "HEAD").stdout.strip())
        _ = self.linked_worktree("first", self.next_commit("first\n"))
        _ = self.linked_worktree("second", self.next_commit("second\n"))
        merged = self.git("rev-parse", "HEAD").stdout.strip()
        waiting = self.linked_worktree("waiting", merged)
        _ = self.git("-C", str(waiting), "commit", "--allow-empty", "-m", "Work not on main")
        _ = self.git("branch", "no-worktree", merged)
        submissions, errors = self.push_and_capture(merged)
        self.assertEqual(submissions, [self.sweep_submission("first", "second"), self.tips_landed_submission()])
        self.assertEqual(errors, "")

    def test_a_push_without_a_merged_worktree_submits_no_sweep_and_says_so(self) -> None:
        submissions, errors = self.push_and_capture(self.next_commit())
        self.assertEqual(submissions, [self.tips_landed_submission()])
        self.assertEqual(errors, f"lint sweep: {self.repo}: no merged branch has a worktree; "
                                 + "the timer sweep covers all folders\n")

    def test_a_push_with_no_known_old_main_submits_no_sweep_and_says_so(self) -> None:
        commit = self.next_commit()
        _ = self.linked_worktree("phase", commit)
        _ = self.git("update-ref", "-d", "refs/remotes/origin/main")
        submissions, errors = self.push_and_capture(commit)
        self.assertEqual(submissions, [self.tips_landed_submission()])
        self.assertIn("the merged branches are not known: ", errors)
        self.assertIn("; the timer sweep covers all folders\n", errors)

    @unittest.skipUnless(sys.platform == "linux", "requires a file name that is not UTF-8")
    def test_an_unreadable_branch_name_does_not_stop_the_tips_submission(self) -> None:
        commit = self.next_commit()
        _ = subprocess.run([b"git", b"-C", os.fsencode(self.repo), b"update-ref", b"refs/heads/bad-\xff", commit.encode()],
                           check=True, capture_output=True, timeout=30)
        submissions, errors = self.push_and_capture(commit)
        self.assertEqual(submissions, [self.tips_landed_submission()])
        self.assertIn("the merged branches are not known: ", errors)

    def test_a_main_push_from_a_linked_worktree_submits_the_sweep(self) -> None:
        commit = self.next_commit()
        linked = self.linked_worktree("phase", commit)
        with (mock.patch.object(worktree_records, "main_checkout_path", return_value=self.repo),
              self.capture_sweep_submissions(exit_status=1) as submissions,
              redirect_stderr(io.StringIO()) as errors):
            result = land_main.land(linked, commit, retry_source=self.repo)
            self.assertIsInstance(land_main.land(linked, commit).push, land_main.AlreadyLanded)
        self.assertIsInstance(result.push, land_main.Pushed)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], commit)
        self.assertEqual(submissions, [self.sweep_submission("phase")])
        self.assertIn("lint sweep: submission failed:", errors.getvalue())

    @unittest.skipUnless(sys.platform == "linux", "requires systemd submission")
    def test_a_direct_main_push_from_a_clone_submits_to_the_configured_checkout(self) -> None:
        clone = self.root / "clone"
        _ = self.git("push", "origin", "HEAD:refs/heads/trunk")
        _ = self.git("clone", "--branch", "trunk", str(self.remote), str(clone))
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "build_folders.conf",
                                 f"main_checkout.remote={self.repo}\n")
        log = self.root / "submissions"
        _ = self.stub("systemd-run", f"""
import json, sys
from pathlib import Path
with Path({str(log)!r}).open("a") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
""")
        env = {**self.environment, **config, "PUSH_TARGET_BRANCH": "main"}
        _ = subprocess.run(["git", "-C", str(clone), "symbolic-ref", "refs/remotes/origin/HEAD",
                            "refs/remotes/origin/trunk"], env=env, check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(clone), "commit", "--allow-empty", "-m", "Publish main"],
                           env=env, check=True, capture_output=True, timeout=30)
        commit = subprocess.check_output(["git", "-C", str(clone), "rev-parse", "HEAD"], env=env, text=True,
                                         timeout=30).strip()
        command = ["bash", str(SCRIPTS / "validate_and_push/push_direct.sh"), "--publish-only", commit]
        result = subprocess.run(command, cwd=clone, env=env, capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], commit)
        self.assertTrue(log.exists(), result.stderr)
        submissions = log.read_text().splitlines()
        # The configured checkout does not have the commit of the clone, so its merged branches are not known.
        self.assertEqual([cast(list[str], json.loads(line)) for line in submissions], [self.tips_landed_submission()[1:]])

        fork = self.root / "fork" / self.remote.name
        fork.parent.mkdir()
        _ = self.git("clone", "--bare", str(self.remote), str(fork))
        _ = subprocess.run(["git", "-C", str(clone), "remote", "set-url", "--push", "origin", str(fork)],
                           env=env, check=True, timeout=30)
        result = subprocess.run(command, cwd=clone, env=env, capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(log.read_text().splitlines(), submissions)

    def test_a_main_push_uses_the_push_url_to_select_the_sweep_repository(self) -> None:
        clone = self.root / "clone"
        _ = self.git("clone", str(self.remote), str(clone))
        fork = self.root / "renamed-fork.git"
        _ = self.git("clone", "--bare", str(self.remote), str(fork))
        _ = self.git("-C", str(clone), "remote", "set-url", "--push", "origin", str(self.remote))
        _ = self.git("-C", str(clone), "remote", "set-url", "origin", str(fork))
        commit = self.next_commit()
        _ = self.linked_worktree("phase", commit)
        _ = self.git("-C", str(clone), "fetch", str(self.repo), commit)
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "build_folders.conf",
                                 f"main_checkout.remote={self.repo}\n")
        with mock.patch.dict(os.environ, config), self.capture_sweep_submissions() as submissions:
            _ = land_main.push_to_origin(clone, f"{commit}:refs/heads/main", land_main.checked_git)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], commit)
        self.assertEqual(submissions, [self.sweep_submission("phase"), self.tips_landed_submission()])

    def test_retirement_submits_a_sweep_of_the_whole_repository(self) -> None:
        with (mock.patch.object(worktree_records, "main_checkout_path", return_value=self.repo),
              self.capture_sweep_submissions() as submissions):
            finished_output.submit_unused_folder_sweep(self.repo)
        self.assertEqual(submissions, [self.sweep_submission(), self.tips_landed_submission()])

    def test_a_relative_ssh_push_path_does_not_match_an_absolute_origin(self) -> None:
        relative = "git@example.invalid:group/remote.git"
        absolute = "ssh://git@example.invalid/group/remote.git"
        _ = self.git("remote", "set-url", "origin", absolute)
        _ = self.git("remote", "set-url", "--push", "origin", relative)
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "build_folders.conf",
                                 f"main_checkout.remote={self.repo}\n")

        with mock.patch.dict(os.environ, config), self.capture_sweep_submissions() as submissions:
            finished_output.submit_unused_folder_sweep(self.repo)
            self.assertEqual(submissions, [])
            _ = self.git("remote", "set-url", "origin", relative)
            finished_output.submit_unused_folder_sweep(self.repo)
        self.assertEqual(len(submissions), 2)
        self.assertEqual(submissions[0][-3:], ["--unused-folders", "--repo", str(self.repo)])
        self.assertEqual(submissions[1], self.tips_landed_submission())

    def test_a_local_push_uses_the_origin_symlink_name_for_the_checkout(self) -> None:
        alias = self.root / "alias.git"
        alias.symlink_to(self.remote, target_is_directory=True)
        _ = self.git("remote", "set-url", "origin", str(alias))
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "build_folders.conf",
                                 f"main_checkout.alias={self.repo}\n")
        commit = self.next_commit()
        _ = self.linked_worktree("phase", commit)

        with mock.patch.dict(os.environ, config), self.capture_sweep_submissions() as submissions:
            _ = land_main.push_to_origin(self.repo, f"{commit}:refs/heads/main", land_main.checked_git)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], commit)
        self.assertEqual(submissions, [self.sweep_submission("phase"), self.tips_landed_submission()])

    def test_an_unchanged_tip_with_a_completion_record_skips_the_push_and_hook(self) -> None:
        self.install_hook()
        commit = self.next_commit()
        _ = land_main.land(self.repo, commit)
        saved = self.completion().read_bytes(), self.completion().stat().st_mtime_ns
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as commands:
            repeated = land_main.land(self.repo, commit)
        self.assertIsInstance(repeated.push, land_main.AlreadyLanded)
        self.assertIsInstance(repeated.hook, land_main.HookSkipped)
        self.assertEqual(self.hook_runs(), [f"{self.repo}|{commit}|main"])
        self.assertEqual((self.completion().read_bytes(), self.completion().stat().st_mtime_ns), saved)
        self.assertFalse(any("push" in cast(list[str], call.args[0]) for call in commands.call_args_list))

    def test_landing_git_commands_use_only_the_requested_config(self) -> None:
        inherited = "'core.fsync'='none'"
        settings = ("Core.Fsync=committed",)
        appended = "'Core.Fsync'='committed'"
        for use_config in (True, False):
            with self.subTest(use_config=use_config), mock.patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": inherited}):
                commit = self.next_commit(f"Config {use_config}\n")
                expected_environment = ({**os.environ, "GIT_CONFIG_PARAMETERS": f"{inherited} {appended}"}
                                        if use_config else None)
                with mock.patch.object(subprocess, "run", wraps=subprocess.run) as commands:
                    if use_config:
                        result = land_main.land(self.repo, commit, git_config=settings)
                    else:
                        result = land_main.land(self.repo, commit)
                self.assertIsInstance(result.push, land_main.Pushed)
                prefix = ["git", "-C", str(self.repo)]
                for command in ([*prefix, "ls-remote", "--symref", "--", "origin", "HEAD", "refs/heads/main"],
                                [*prefix, "push", "origin", f"{commit}:refs/heads/main"]):
                    commands.assert_any_call(command, capture_output=True, text=True, check=False,
                                             timeout=None, env=expected_environment, pass_fds=mock.ANY)
                self.assertEqual(sum("ls-remote" in cast(list[str], call.args[0])
                                     for call in commands.call_args_list), 1)
                self.assertEqual(os.environ["GIT_CONFIG_PARAMETERS"], inherited)

    def test_landing_refuses_hook_settings_before_running_git(self) -> None:
        for key in ("core.hooksPath", "hook.secret-check.event"):
            with self.subTest(key=key), mock.patch.object(subprocess, "run") as commands:
                with self.assertRaises(land_main.LandError) as error:
                    _ = land_main.land(self.repo, "HEAD", git_config=(f"{key}=invalid",))
                self.assertIn(key, str(error.exception))
                self.assertIn("core.fsync", str(error.exception))
                commands.assert_not_called()

    def test_a_failed_hook_keeps_the_cli_successful_and_retries_on_the_same_tip(self) -> None:
        self.install_hook()
        _ = self.write(Path(self.environment["TEST_HOOK_FAIL"]), "fail\n")
        commit = self.next_commit()
        first = self.run_in_repo(sys.executable, str(SCRIPTS / "lib/land_main.py"),
                                 "--checkout", str(self.repo), "--commit", commit)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn(f"land_main: pushed {commit} on main", first.stdout)
        self.assertIn("post-push hook: failed (exit 9); rerun:", first.stderr)
        self.assertIn(f"LANDED_SHA={commit}", first.stderr)
        self.assertIn("LANDED_BRANCH=main", first.stderr)
        self.assertFalse(self.completion().exists())
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), commit)
        failed = land_main.land(self.repo, commit)
        self.assertIsInstance(failed.push, land_main.AlreadyLanded)
        self.assertIsInstance(failed.hook, land_main.HookFailed)
        assert isinstance(failed.hook, land_main.HookFailed)
        self.assertEqual(failed.hook.exit_code, 9)
        self.assertIn(failed.hook.rerun_command, first.stderr)
        Path(self.environment["TEST_HOOK_FAIL"]).unlink()
        repeated = land_main.land(self.repo, commit)
        self.assertIsInstance(repeated.push, land_main.AlreadyLanded)
        self.assertIsInstance(repeated.hook, land_main.HookDone)
        self.assertEqual(self.hook_runs(), [f"{self.repo}|{commit}|main"] * 3)
        self.assertEqual(self.completion().read_text(), commit + "\n")

    def test_a_failed_hook_rerun_keeps_the_requested_git_config(self) -> None:
        self.install_hook()
        _ = self.write(Path(self.environment["TEST_HOOK_FAIL"]), "fail\n")
        commit = self.next_commit()
        settings = ("core.fsync=committed",)
        failed = land_main.land(self.repo, commit, git_config=settings)
        assert isinstance(failed.hook, land_main.HookFailed)
        self.assertIn(" --git-config core.fsync=committed", failed.hook.rerun_command)

        Path(self.environment["TEST_HOOK_FAIL"]).unlink()
        # The lock path read in main_push_lock is outside the landing Git calls.
        with self.private_hook_folder(), mock.patch.object(land_main, "run_git", wraps=land_main.run_git) as commands:
            self.assertIsInstance(land_main.retry_hook(self.repo, commit, "main", "", git_config=settings),
                                  land_main.HookDone)
        self.assertTrue(commands.call_args_list)
        for call in commands.call_args_list:
            environment = cast(dict[str, str] | None, call.kwargs.get("environment"))
            assert environment is not None, call
            self.assertEqual(environment["GIT_CONFIG_PARAMETERS"], "'core.fsync'='committed'")

    def test_a_commit_behind_origin_skips_the_push_and_hook(self) -> None:
        self.install_hook()
        commit = self.next_commit("older\n")
        newer = self.next_commit("newer\n")
        _ = self.git("push", "origin", "main")
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as commands:
            result = land_main.land(self.repo, commit)
        self.assertIsInstance(result.push, land_main.AlreadyLanded)
        self.assertIsInstance(result.hook, land_main.HookSkipped)
        self.assertEqual(result.commit, commit)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), newer)
        self.assertFalse(any("push" in cast(list[str], call.args[0]) for call in commands.call_args_list))
        self.assertEqual(self.hook_runs(), [])
        self.assertFalse(self.completion().exists())

    def test_a_diverged_origin_refuses_the_landing_without_running_the_hook(self) -> None:
        self.install_hook()
        _ = self.git("switch", "-c", "other")
        remote = self.next_commit("remote\n")
        _ = self.git("push", "origin", "HEAD:refs/heads/main")
        _ = self.git("switch", "main")
        local = self.next_commit("local\n")
        with self.assertRaises(land_main.NotFastForward):
            _ = land_main.land(self.repo, local)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0], remote)
        self.assertEqual(self.hook_runs(), [])
        self.assertFalse(self.completion().exists())

    def test_an_unreadable_completion_record_runs_the_hook_after_landing(self) -> None:
        self.install_hook()
        commit = self.next_commit()
        record = self.completion()
        _ = self.write(record, commit + "\n")
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == record:
                raise PermissionError("unreadable completion record")
            return read_text(path, encoding=encoding, errors=errors)

        with mock.patch.object(Path, "read_text", new=read):
            result = land_main.land(self.repo, commit)
        self.assertIsInstance(result.push, land_main.Pushed)
        self.assertIsInstance(result.hook, land_main.HookDone)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), commit)
        self.assertEqual(self.hook_runs(), [f"{self.repo}|{commit}|main"])
        self.assertEqual(record.read_text(), commit + "\n")

    def test_a_feature_branch_skips_the_behavior_check_even_with_an_altered_test(self) -> None:
        self.install_hook()
        test = self.write(self.repo / "test_feature.py", "def test_fixture():\n    assert 1\n")
        _ = self.git("add", test.name)
        _ = self.next_commit()
        _ = self.git("push", "origin", "HEAD:refs/heads/feature")
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        main = self.git("rev-parse", "origin/main").stdout.strip()
        commit = self.next_commit()
        with mock.patch.object(behavior_check, "require_review", wraps=behavior_check.require_review) as check:
            result = land_main.land(self.repo, commit, "feature")
        check.assert_not_called()
        self.assertIsInstance(result.push, land_main.Pushed)
        self.assertIsInstance(result.hook, land_main.HookSkipped)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/feature").stdout.split()[0], commit)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), main)
        self.assertEqual(self.hook_runs(), [])
        self.assertFalse(self.completion().exists())

    def test_the_remote_default_branch_requires_review_even_with_a_stale_local_head(self) -> None:
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "behavior_check.conf", "enabled=true\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config)))
        test = self.write(self.repo / "test_default.py", "def test_fixture():\n    assert 1\n")
        _ = self.git("add", test.name)
        base = self.next_commit()
        _ = self.git("push", "origin", "HEAD:refs/heads/trunk", "HEAD:refs/heads/main")
        _ = self.git("--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/trunk")
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        head = self.next_commit()
        nested = self.repo / "nested"
        nested.mkdir()
        for local_head in ("missing", "stale"):
            with self.subTest(local_head=local_head):
                if local_head == "stale":
                    _ = self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
                with self.assertRaisesRegex(land_main.LandError, "no review is on record"):
                    _ = land_main.land(nested, head, "trunk")
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/trunk").stdout.split()[0], base)
        with mock.patch.object(behavior_check, "require_review", wraps=behavior_check.require_review) as check:
            result = land_main.land(self.repo, head, "main")
        check.assert_not_called()
        self.assertIsInstance(result.push, land_main.Pushed)

    def test_a_checkout_without_a_hook_lands_and_reports_the_absent_hook(self) -> None:
        commit = self.next_commit()
        result = land_main.land(self.repo, commit)
        self.assertIsInstance(result.push, land_main.Pushed)
        self.assertIsInstance(result.hook, land_main.HookAbsent)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), commit)
        self.assertFalse(self.completion().exists())

    def test_the_landing_cli_reuses_the_parent_cli_lock_hold(self) -> None:
        self.install_hook()
        commit = self.next_commit()
        result = self.run_in_repo(
            str(SCRIPTS / "lib/py"), str(SCRIPTS / "lib/main_push_lock.py"),
            "--checkout", str(self.repo), "--", str(SCRIPTS / "lib/py"),
            str(SCRIPTS / "lib/land_main.py"), "--checkout", str(self.repo), "--commit", commit,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"land_main: pushed {commit} on main", result.stdout)
        self.assertIn("post-push hook: done", result.stdout)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), commit)
        self.assertEqual(self.hook_runs(), [f"{self.repo}|{commit}|main"])
        self.assertEqual(len((self.repo / ".git" / main_push_lock.RECORD_NAME).read_text().splitlines()), 1)

    def test_the_land_requires_clear_or_yes_for_an_altered_test(self) -> None:
        config = config_environment(self.root / "config")
        _ = write_config_fixture(Path(config["CONF_DIR"]) / "behavior_check.conf", "enabled=true\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config)))
        test = self.write(self.repo / "test_approval.py", "def test_fixture():\n    assert 1\n")
        _ = self.git("add", test.name)
        base = self.next_commit("test base\n")
        _ = self.git("push", "origin", "main")
        _ = self.write(test, "def test_fixture():\n    assert 2\n")
        head = self.next_commit("alter a test\n")
        change = behavior_check.GitRange(self.repo, base, head)
        tests = behavior_check.changed_tests(change)
        assert isinstance(tests, behavior_check.ChangedTests)
        key = tests.key
        no = behavior_check.Answered("Q1", "fixture-id", behavior_check.Approval.NO, "No", datetime.now(timezone.utc))
        waiting = behavior_check.Waiting("Q1", "fixture-id")
        for record in (behavior_check.NoReview.MISSING, waiting, no):
            with self.subTest(record=record):
                if record is not behavior_check.NoReview.MISSING:
                    behavior_check.write_record(key, record)
                with self.assertRaises(land_main.LandError) as refused:
                    _ = land_main.land(self.repo, head)
                self.assertIn("test_approval.py::test_fixture", str(refused.exception))
                self.assertIn(change.command("run"), str(refused.exception))
                self.assertEqual(self.git("ls-remote", "origin", "main").stdout.split()[0], base)
        behavior_check.write_record(key, behavior_check.Clear(self.root / "reply.txt"))
        with self.assertRaisesRegex(land_main.LandError, "no valid proof"):
            _ = land_main.land(self.repo, head)

        folder = self.root / "review"
        reply = self.write(folder / "completed-reply.txt", '[{"test":"test_approval.py::test_fixture","finding":"none"}]')
        _ = self.write(folder / "review-key", key)
        _ = self.write(behavior_check.record_path(key).with_suffix(".run"), str(folder))
        behavior_check.write_record(key, behavior_check.Clear(reply))
        with mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root):
            self.assertIsInstance(land_main.land(self.repo, head).push, land_main.Pushed)
