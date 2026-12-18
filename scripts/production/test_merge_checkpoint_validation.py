"""Exercise checkpoint merges against disposable repositories and command stubs."""

from __future__ import annotations

from scripts.production import checkpoint_gate

from contextlib import redirect_stdout
from io import StringIO
import os
import shutil
import sys
import unittest
from unittest import mock
from pathlib import Path
from typing import final

from scripts.production import merge_checkpoint
from scripts.production import staff
from scripts.production.production_doc import read_new_production

# Importable once merge_checkpoint has put scripts/lib on the path.


from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.production.merge_checkpoint_test_support import DELIVERS, MergeCheckpointFixture, SCRIPT, STARTED, STUB, TRIAL, configure_test_environment


def setUpModule() -> None:
    configure_test_environment()


@final
class MergeCheckpointTests(MergeCheckpointFixture):
    def test_direct_push_to_the_remote_default_branch_requires_test_review(self) -> None:
        production = read_new_production(self.doc, "example")
        branch = production.merge_branch
        _ = self.git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=self.origin)
        _ = self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        path = "test_guard.py"
        self.write(self.checkout, path, "def test_move():\n    assert 1\n")
        _ = self.git("add", path)
        _ = self.git("commit", "-m", "Add a test")
        _ = self.git("push", "origin", branch)
        base = self.git("rev-parse", "HEAD")
        self.write(self.checkout, path, "def test_move():\n    assert 2\n")
        _ = self.git("commit", "-am", "Change the test")
        tip = self.git("rev-parse", "HEAD")
        with mock.patch.dict(os.environ, self.env), self.assertRaises(checkpoint_gate.Stop) as result:
            _ = merge_checkpoint.push_git(production, tip)
        self.assertEqual((result.exception.step, result.exception.state), ("push", "held"))
        self.assertIn("no review is on record", result.exception.detail)
        self.assertIn(f"--base {base} --commit {tip}", result.exception.detail)
        self.assertEqual(self.git("rev-parse", f"refs/heads/{branch}", cwd=self.origin), base)

    def test_conflict_holds_with_no_merge_left_behind(self) -> None:
        self.write(self.checkout, "src/alpha.txt", "main side\n")
        _ = self.git("add", "src/alpha.txt")
        _ = self.git("commit", "-m", "other change")
        sha = self.checkpoint(content="unit side\n")
        result = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(result, "held", "conflict")
        self.assertIn("new hash", result.process.stdout)
    def test_other_unit_overlap_is_reported_as_data(self) -> None:
        self.write(self.other, "shared.txt", "beta branch\n")
        _ = self.git("add", "shared.txt", cwd=self.other)
        _ = self.git("commit", "-m", "beta shared edit", cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        self.write(self.other, "shared.txt", "beta uncommitted\n")
        sha = self.checkpoint("shared.txt", "alpha shared\n")
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("beta", result.process.stdout)
        self.assertIn("shared.txt", result.process.stdout)
    def test_changed_example_gets_its_own_verify_call(self) -> None:
        self.executable(self.bin / "cargo", '''#!/usr/bin/env python3
import json
from pathlib import Path
import sys

if sys.argv[1:] != ["metadata", "--no-deps", "--format-version", "1"]:
    sys.exit(99)
folder = Path.cwd()
print(json.dumps({"packages": [{
    "manifest_path": str(folder / "Cargo.toml"),
    "targets": [{"name": "demo", "kind": ["example"], "src_path": str(folder / "examples/demo.rs")}],
}]}))
''')
        self.write(self.unit, "crates/alpha/Cargo.toml", '[package]\nname = "alpha"\nversion = "0.1.0"\n')
        self.write(self.unit, "crates/alpha/examples/demo.rs", "fn main() {}\n")
        _ = self.git("add", "crates/alpha", cwd=self.unit)
        _ = self.git("commit", "-m", "add example", cwd=self.unit)
        sha = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        calls = self.events("verify.sh")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "test")
        self.assertEqual(calls[1][0], "example")
        self.assertIn("alpha", calls[1])
        self.assertIn("demo", calls[1])
    def test_default_validate_and_push_failure_undoes_unpushed_merge(self) -> None:
        self.push = ""
        self.production_doc()
        sha = self.checkpoint()
        _ = (self.state / "fail-validate_and_push.sh").touch()
        result = self.run_checkpoint(sha)
        self.assertIn("failed", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), result.before)
        self.assertEqual(self.events("validate_and_push.sh"), [[
            "--quick", "--to", "production", "--fix-commit",
            "ci(example): format fixes after alpha phase 2", "--validate-only",
        ]])
        self.assertEqual(self.events("push_direct.sh"), [])
        self.assertEqual(self.events("review_regime.py"), [])

    def test_a_commit_added_during_validation_never_reaches_origin(self) -> None:
        self.push = "validate_and_push"
        self.production_doc()
        self.executable(self.bin / "validate_and_push.sh", STUB + '''
import subprocess
tested = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=TEST_HANG_GUARD_SECS).strip()
(state / "validated-tip").write_text(tested)
''')
        validation_push = merge_checkpoint.run_validation_push

        def move_gate_before_publish(command: list[str], checkout: Path, log: Path, environment: dict[str, str],
                                     *, pass_fds: tuple[int, ...] = ()) -> str:
            if "--publish-only" in command:
                self.assertEqual(checkout, self.gate_checkout)
                _ = self.git("commit", "--allow-empty", "-m", "Operator commit during validation", cwd=checkout)
            return validation_push(command, checkout, log, environment, pass_fds=pass_fds)

        with mock.patch.object(merge_checkpoint, "run_validation_push", side_effect=move_gate_before_publish):
            result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        operator = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=self.gate_checkout),
                         "Operator commit during validation")
        tested = (self.state / "validated-tip").read_text()
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tested)
        self.assertEqual(self.git("rev-parse", "HEAD"), tested, result.process.stdout)
        self.assertEqual(self.git("rev-parse", f"{operator}^"), tested)
        self.assertNotIn(operator, self.git("rev-list", f"{result.before}..production", cwd=self.origin).splitlines())
        self.assertEqual([call[:2] for call in self.events("push_direct.sh")],
                         [["--publish-only", tested], ["--follow-published", tested]])

    def test_a_validated_push_publishes_the_tested_commit(self) -> None:
        self.push = "validate_and_push"
        self.production_doc()
        result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual([call[:2] for call in self.events("push_direct.sh")],
                         [["--publish-only", tip], ["--follow-published", tip]])

    def test_cancel_prior_reaches_validate_and_push_only_when_requested(self) -> None:
        self.push = "validate_and_push"
        self.production_doc()
        # The publication holds the main push lock; validation runs alone in its private copy.
        self.executable(self.root / "home-stubs/push_direct.sh", STUB + '''
with (state / "validation-locks").open("a") as output:
    output.write(os.environ.get("MAIN_PUSH_LOCK_HELD", "missing") + "\\n")
''')
        first = self.checkpoint()
        first_result = self.run_checkpoint(first)
        self.assertEqual(first_result.process.returncode, 0, first_result.process.stderr + first_result.process.stdout)
        second = self.checkpoint(content="second\n")
        second_result = self.run_checkpoint(second, "--cancel-prior", phase="3")
        self.assertEqual(second_result.process.returncode, 0,
                         second_result.process.stderr + second_result.process.stdout)
        calls = self.events("validate_and_push.sh")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--cancel-prior", calls[0])
        self.assertIn("--cancel-prior", calls[1])
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.assertEqual((self.state / "validation-locks").read_text().splitlines(),
                         [str(common / "main-push.lock")] * len(calls))
    def test_a_checkpoint_without_a_change_review_line_is_held_before_merge(self) -> None:
        from scripts.production import change_review

        with self.subTest(line="malformed on a non-checkpoint commit"):
            malformed = self.dated_checkpoint("Show waiting and starting session states\n\n"
                                             + "Change-Review: a worker reads waiting")
            result = self.run_checkpoint(malformed)
            self.assertEqual(result.process.returncode, 1)
            self.assert_stopped_before_merge(result, "held", "needs three parts")
            self.assertIn(malformed[:change_review.SHORT], result.process.stdout)
            self.assertNotIn("change review: ok", result.process.stdout)
        sha = self.dated_checkpoint("checkpoint(alpha): grid fades")
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 1)
        self.assert_stopped_before_merge(result, "held", "checkpoint(alpha): grid fades: no Change-Review line")
        self.assertIn(sha[:change_review.SHORT], result.process.stdout)
        self.assertIn("change review: held — commits without a Change-Review line:", result.process.stdout)
        self.assertIn("Make a plain commit with Change-Review lines that describe the change.", result.process.stdout)
        self.assertIn(f"Add a `{change_review.COVERS}: <hash>` line for each listed commit.", result.process.stdout)
    def test_a_visible_checkpoint_without_an_image_is_held_before_merge(self) -> None:
        line = "Change-Review: The grid fades | Open Hana | The grid appears"
        with mock.patch.dict(self.env, {"GIT_COMMITTER_DATE": "2026-11-16T00:00:00-05:00",
                                       "GIT_AUTHOR_DATE": "2026-10-15T12:00:00-04:00"}):
            sha = self.checkpoint(subject="checkpoint(alpha): grid fades\n\n" + line)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 1)
        self.assert_stopped_before_merge(result, "held", "has no image")
        self.assertIn(sha[:8] + " checkpoint(alpha): grid fades:", result.process.stdout)
        self.assertIn("change_review.py image --image <png>", result.process.stdout)
        self.assertIn(line, result.process.stdout)

    def test_a_visible_checkpoint_before_the_image_cutoff_passes_without_an_image(self) -> None:
        line = "Change-Review: The grid fades | Open Hana | The grid appears"
        with mock.patch.dict(self.env, {"GIT_COMMITTER_DATE": "2026-11-15T23:59:59-05:00",
                                       "GIT_AUTHOR_DATE": "2026-11-17T12:00:00-05:00"}):
            sha = self.checkpoint(subject="checkpoint(alpha): grid fades\n\n" + line)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("change review: ok — 1 unit commit(s) carry their Change-Review lines", result.process.stdout)
        self.assertNotIn("has no image", result.process.stdout + result.process.stderr)

    def test_a_merge_adds_a_row_per_visible_change_to_the_named_list(self) -> None:
        self.promotions = str(self.promote)
        review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        _ = review.write_text("## To review\n\n| # | Change | Merged | On the Mac build | How to check |\n"
                              + "| --- | --- | --- | --- | --- |\n| C7 | old | 2026-10-14 | yes | - |\n", encoding="utf-8")
        self.production_doc(change_review=review)
        sha = self.dated_checkpoint("checkpoint(alpha): grid fades\n\n"
                                    + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef\n"
                                    + "Change-Review: none — the merge script")
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        merged = self.git("rev-parse", "--short=8", "HEAD")
        with mock.patch.dict(os.environ, self.env):
            member = next(row for row in staff.snapshot().find(kind="unit") if row.name == "alpha")
            producer = member.id
            assert isinstance(member.parent, staff.ReportsTo)
            production = member.parent.id
        self.assertRegex(review.read_text(encoding="utf-8").splitlines()[-1],
                         rf"^\| C8 \| The grid fades gently \| \d{{4}}-\d\d-\d\d \d\d:\d\d · {merged} \| not yet \| Run `hana` in a natedev terminal\. You see: The grid lines fade out farther away \| {production} \| {producer} \| 012345abcdef \| L1 \|$")
        self.assertIn("change review: ok — 1 row(s) added", result.process.stdout)
        self.assertNotIn("change review: drift", result.process.stdout)
        self.assertEqual(self.git("status", "--porcelain"), "")
    def test_a_production_without_a_list_writes_no_rows(self) -> None:
        self.production_doc(with_change_review=False)
        for message in ("checkpoint(alpha): grid fades\n\nChange-Review: none — the merge script",
                        "Show waiting and starting session states\n\n"
                        + "Change-Review: Sessions show waiting | Read the session list | The state reads waiting | image 012345abcdef"):
            with self.subTest(message=message):
                sha = self.dated_checkpoint(message)
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                self.assertIn("change review: ok — the production doc has no Change review line; no rows written",
                              result.process.stdout)
                self.assertIn("change review: ok — 1 unit commit(s) carry their Change-Review lines",
                              result.process.stdout)

    def test_a_production_without_a_list_holds_code_without_a_change_review_line(self) -> None:
        message = "Show waiting and starting session states"
        sha = self.dated_checkpoint(message)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        self.assert_stopped_before_merge(result, "held", f"{sha[:8]} {message}: no Change-Review line")
        self.assertNotIn("change review: ok", result.process.stdout)

    def test_absent_optional_fields_default_to_validate_push_without_promotion(self) -> None:
        self.push = ""
        self.production_doc()
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(len(self.events("validate_and_push.sh")), 1)
        self.assertIn("promote: ok — no promotion configured", result.process.stdout)
        self.assertEqual(self.events("ssh"), [])
    def test_delivers_line_is_merge_body_before_trailer(self) -> None:
        sha = self.checkpoint()
        result = self.run_checkpoint(sha, delivers="Delivers one reusable checkpoint command.")
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        subject = f"Merge alpha phase 2 ({sha[:7]}) into production"
        self.assertEqual(self.git("log", "-1", "--format=%B"),
                         subject + "\n\nDelivers one reusable checkpoint command.\n\n"
                         + "Co-authored-by: Test <test@example.invalid>\n\nChange-Review-Item: L1")
    def test_a_unit_outside_the_merge_line_is_refused_before_merge(self) -> None:
        sha = self.checkpoint()
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            alpha, = (row for row in staff.snapshot().find(kind="unit") if row.name == "alpha")
            helper = fixture_member("worker", name="alpha-helper", parent=alpha.id)
        for caller in (alpha, helper):
            with self.subTest(caller=caller.name):
                self.env["CLAUDE_CODE_SESSION_ID"] = caller.current_session
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 1)
                self.assertIn(f"{caller.name} is not in the merge line of example: "
                              + "queue the checkpoint with land_queue.py add", result.process.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.events("checkpoint-test"), [])

    def test_a_worker_of_the_showrunner_runs_the_merge(self) -> None:
        sha = self.checkpoint()
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            owner, = (row for row in staff.snapshot().find(kind="showrunner") if row.name == "example")
            self.env["CLAUDE_CODE_SESSION_ID"] = fixture_member("worker", name="example-merge", parent=owner.id).current_session
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertNotIn("merge line", result.process.stdout)

    def test_missing_or_empty_delivers_is_refused_before_merge(self) -> None:
        sha = self.checkpoint()
        for delivers in (None, ""):
            with self.subTest(delivers=delivers):
                result = self.run_checkpoint(sha, delivers=delivers)
                self.assertEqual(result.process.returncode, 1)
                self.assertIn("input: failed", result.process.stdout)
                self.assertIn("--delivers", result.process.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.events("checkpoint-test"), [])
    def test_git_push_rejection_restores_merge_branch(self) -> None:
        sha = self.checkpoint()
        self.executable(self.origin / "hooks/pre-receive", "#!/bin/sh\nexit 1\n")
        result = self.run_checkpoint(sha)
        self.assertIn("push: failed", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), result.before)
        self.assertEqual(self.events("review_regime.py"), [])
        self.assertEqual(self.events("style_sync.py"), [])
    def test_style_notification_observes_the_successfully_pushed_tip(self) -> None:
        observer = STUB + '''
import fcntl
import subprocess
tip = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
common = subprocess.run(["git", "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True).stdout.strip()
with (Path(common) / "main-push.lock").open("a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_state = "held"
    else:
        lock_state = "free"
with (state / "refreshed-test-locks").open("a") as output:
    output.write(lock_state + "\\n")
(state / "refreshed-test-tip").write_text(tip)
'''
        for name in ("verify.sh", "checkpoint-test"):
            self.executable(self.bin / name, observer)
        checkpoint = self.checkpoint()
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.events("style_sync.py"), [[
            "notify", "--repo-dir", str(self.checkout), "--branch", "production", "--tip", tip,
        ]])
        self.assertEqual((self.state / "notified-tip").read_text(), tip)
        self.assertEqual((self.state / "refreshed-test-locks").read_text().splitlines(), ["free"])
        with self.subTest(refresh="main moved"):
            main = self.push_main_change("crates/main-proof/Cargo.toml",
                                         '[package]\nname = "main-proof"\nversion = "0.1.0"\n')
            completion = merge_checkpoint.checkpoint_step_record(self.checkout, tip, "promotion")
            completion.unlink()
            resumed = self.run_checkpoint(checkpoint)
            self.assertEqual(resumed.process.returncode, 0, resumed.process.stdout + resumed.process.stderr)
            refreshed = self.git("rev-parse", "HEAD")
            self.assertEqual((self.state / "refreshed-test-locks").read_text().splitlines(), ["free", "held", "held"])
            self.assertEqual(refreshed, (self.state / "refreshed-test-tip").read_text())
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), refreshed)
            self.assertEqual(self.git("merge-base", "--is-ancestor", main, refreshed), "")
            self.assertIn(["test", "main-proof"], self.events("verify.sh"))
        with self.subTest(refresh="main has a malformed manifest"):
            before_refresh = self.git("rev-parse", "HEAD")
            writer = self.root / "main-fix-writer"
            self.write(writer, "crates/main-proof/Cargo.toml", "[package\n")
            _ = self.git("add", "crates/main-proof/Cargo.toml", cwd=writer)
            _ = self.git("commit", "-m", "malformed manifest on main", cwd=writer)
            _ = self.git("push", "origin", "main", cwd=writer)
            completion.unlink()
            refused = self.run_checkpoint(checkpoint)
            self.assertEqual(refused.process.returncode, 1, refused.process.stdout + refused.process.stderr)
            self.assertRegex(refused.process.stdout, r"red: failed — [^\n]+/crates/main-proof/Cargo\.toml: "
                                                     + r"Expected '\]' at the end of a table declaration")
            self.assertEqual(self.git("rev-parse", "HEAD"), before_refresh)
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), before_refresh)
            self.assertEqual(self.git("status", "--porcelain"), "")
    def test_notification_value_error_leaves_the_completed_checkpoint_successful(self) -> None:
        sha = self.checkpoint()
        original_notify = merge_checkpoint.notify_style

        def malformed_notification(checkout: Path, branch: str, tip: str) -> bool:
            with mock.patch("scripts.production.merge_checkpoint.subprocess.run", side_effect=ValueError("invalid production")):
                return original_notify(checkout, branch, tip)

        arguments = [str(SCRIPT), "--production", "example", "alpha", "2", sha,
                     "--started", STARTED, "--scratch", str(self.root / "scratch"),
                     "--review-trial", TRIAL, "--delivers", DELIVERS]
        output = StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", arguments), mock.patch.object(
            merge_checkpoint, "notify_style", side_effect=malformed_notification,
        ), redirect_stdout(output):
            code = merge_checkpoint.main()
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("style sync: invalid production", output.getvalue())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "production", cwd=self.origin))
    def test_diverged_main_conflict_restores_clean_merge_branch(self) -> None:
        sha = self.checkpoint(content="unit side\n")
        main_writer = self.root / "main-writer"
        _ = self.git("clone", "-b", "main", str(self.origin), str(main_writer), cwd=self.root)
        _ = self.git("config", "user.name", "Checkpoint Test", cwd=main_writer)
        _ = self.git("config", "user.email", "checkpoint@example.invalid", cwd=main_writer)
        self.write(main_writer, "src/alpha.txt", "main side\n")
        _ = self.git("add", "src/alpha.txt", cwd=main_writer)
        _ = self.git("commit", "-m", "conflicting main edit", cwd=main_writer)
        _ = self.git("push", "origin", "main", cwd=main_writer)
        result = self.run_checkpoint(sha)
        self.assertIn("push: held", result.process.stdout)
        self.assertIn("src/alpha.txt", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertNotEqual(merge_checkpoint.git(self.checkout, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode, 0)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), result.before)

    def test_push_main_conflict_preserves_checkout_before_push_and_during_recovery(self) -> None:
        for already_pushed in (False, True):
            with self.subTest(already_pushed=already_pushed):
                if already_pushed:
                    shutil.rmtree(self.root)
                    _ = shutil.copytree(self.fixture_snapshot, self.root)
                    self.bind_fixture(self.root)
                _ = self.checkpoint(content="unit alpha\n")
                checkpoint = self.checkpoint("src/beta.txt", "unit beta\n")
                if already_pushed:
                    _ = self.git("merge", "--no-ff", "-m", "merge checkpoint", checkpoint)
                    _ = self.git("push", "origin", "production")
                for path in ("src/alpha.txt", "src/beta.txt"):
                    self.write(self.promote, path, "main side\n")
                _ = self.git("add", "src", cwd=self.promote)
                _ = self.git("commit", "-m", "conflicting main edits", cwd=self.promote)
                _ = self.git("push", "origin", "main", cwd=self.promote)
                showrunner = self.showrunner_state()
                published = self.git("rev-parse", "production", cwd=self.origin)

                result = self.run_checkpoint(checkpoint).process

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("push: held", result.stdout)
                self.assertIn("src/alpha.txt, src/beta.txt", result.stdout)
                self.assertIn("merge origin/main into the merge branch", result.stdout)
                self.assertIn("run the push again", result.stdout)
                self.assertNotEqual(merge_checkpoint.git(self.checkout, "rev-parse", "-q", "--verify",
                                                         "MERGE_HEAD").returncode, 0)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)

    def test_red_package_resets_merge_and_known_flake_continues(self) -> None:
        self.write(self.unit, "crates/alpha/Cargo.toml", '[package]\nname = "alpha"\nversion = "0.1.0"\n')
        self.write(self.unit, "crates/alpha/src/lib.rs", "pub fn value() -> i32 { 1 }\n")
        _ = self.git("add", "crates/alpha", cwd=self.unit)
        _ = self.git("commit", "-m", "add package", cwd=self.unit)
        sha = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        _ = (self.state / "fail-always-test").touch()
        failed = self.run_checkpoint(sha)
        self.assertIn("test: ", failed.process.stdout)
        self.assertIn("red: failed", failed.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), failed.before)
        self.assertEqual(len(self.events("verify.sh")), 2)
        (self.state / "fail-always-test").unlink()
        _ = (self.state / "fail-once-test").touch()
        self.known_flakes = "alpha"
        self.production_doc()
        passed = self.run_checkpoint(sha)
        self.assertEqual(passed.process.returncode, 0, passed.process.stderr + passed.process.stdout)
        self.assertEqual(len(self.events("verify.sh")), 4)
        self.assertIn("flake", self.log.read_text().lower())
    def test_a_docs_path_under_a_workspace_root_runs_no_package_test(self) -> None:
        self.write(self.unit, "crates/alpha/Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n')
        self.write(self.unit, "crates/alpha/docs/as-built/pane.md", "# Pane\n")
        _ = self.git("add", "crates/alpha", cwd=self.unit)
        _ = self.git("commit", "-m", "docs only", cwd=self.unit)
        sha = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        _ = (self.state / "fail-always-test").touch()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(self.events("verify.sh"), [])
    def test_two_backticked_known_flakes_each_count_green_alone(self) -> None:
        self.write(self.unit, "crates/alpha/Cargo.toml",
                   '[workspace]\nresolver = "2"\nmembers = ["crate-a", "crate-b"]\n')
        for package in ("crate-a", "crate-b"):
            self.write(self.unit, f"crates/alpha/{package}/Cargo.toml",
                       f'[package]\nname = "{package}"\nversion = "0.1.0"\n')
            self.write(self.unit, f"crates/alpha/{package}/src/lib.rs", "pub fn value() {}\n")
            _ = (self.state / f"fail-once-test-{package}").touch()
        _ = self.git("add", "crates/alpha", cwd=self.unit)
        _ = self.git("commit", "-m", "two packages", cwd=self.unit)
        sha = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        self.known_flakes = "`crate-a`, `crate-b`"
        self.production_doc()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("known flake crate-a", self.log.read_text(encoding="utf-8"))
        self.assertIn("known flake crate-b", self.log.read_text(encoding="utf-8"))
        self.assertEqual(self.events("verify.sh"), [
            ["test", "crate-a", "+", "test", "crate-b"], ["test", "crate-b"],
            ["test", "crate-a"], ["test", "crate-b"],
        ])
    def test_known_flaky_tests_rerun_alone_and_an_unlisted_failure_stays_red(self) -> None:
        """cargo-liner-style: a whole verify.sh merge test where two known flaky tests failed."""
        reader = "shim_registration::reader_scenarios::reader_attributes_compiler_cache"
        locale = "shim_registration::reader_scenarios::reader_accepts_live_writer_under_different_locale"
        rows = "".join(f"        FAIL [  12.202s] ({count}/1067) cargo-tile::unit_tests {test}\n"
                       for count, test in ((1012, reader), (1013, locale)))
        # nextest prints each failure again after its Summary line.
        _ = (self.state / "fail-rows").write_text(rows + "     Summary [ 80.1s] 1067 tests run\n" + rows)
        sha = self.checkpoint()
        self.known_flaky_tests = f"`{reader}`"
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test cargo-tile`")
        failed = self.run_checkpoint(sha)
        self.assertIn("red: failed", failed.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), failed.before)
        # The base check runs the red tests alone on the tip before the merge; they pass there.
        self.assertEqual(self.events("verify.sh"), [["test", "cargo-tile"], ["test", "cargo-tile"],
                                                    ["test", "cargo-tile", "--filter", locale, "--filter", reader]])
        self.assertIn(f"send alpha: repair merge test 1 ({locale}, {reader})", failed.process.stdout)
        self.assertNotIn("merge director:", failed.process.stdout)
        (self.state / "events.jsonl").unlink()
        self.known_flaky_tests = f"`{reader}`, `{locale}` — red only under load"
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test cargo-tile`")
        passed = self.run_checkpoint(sha)
        self.assertEqual(passed.process.returncode, 0, passed.process.stderr + passed.process.stdout)
        self.assertEqual(self.events("verify.sh"), [
            ["test", "cargo-tile"],
            ["test", "cargo-tile", "--filter", locale, "--filter", reader],
        ])
        self.assertIn(f"known flaky tests {locale}, {reader}: red in merge test 1, green alone",
                      self.log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    _ = unittest.main()
