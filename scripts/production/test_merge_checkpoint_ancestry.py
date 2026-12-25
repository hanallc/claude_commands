"""Merge checkpoint tests for ancestry."""
from __future__ import annotations

from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import isolated_staff_file, unit_membership, recorded_showrunner
from scripts.production import staff
from contextlib import redirect_stdout
from io import StringIO
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import final
from scripts.production import land_queue, merge_checkpoint
from scripts.production import showrunners
from scripts.production.merge_checkpoint_test_support import DELIVERS, STARTED, STUB, TRIAL
from scripts.production.checkpoint_merge_test_support import CheckpointMergeFixture
from scripts.production.checkpoint_run_test_support import set_up_checkpoint_merge


def setUpModule() -> None:
    set_up_checkpoint_merge()


@final
class MergeCheckpointTests(CheckpointMergeFixture):
    def test_as_built_merges_after_code_checkpoint_reaches_branch_through_second_parent(self) -> None:
        first = self.run_checkpoint(self.checkpoint())
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        code_merge = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-b", "integration", "HEAD^1")
        _ = self.git("commit", "--allow-empty", "-m", "Independent integration")
        _ = self.git("merge", "--no-ff", "-m", "Integrate production", "production")
        _ = self.git("branch", "-f", "production", "HEAD")
        _ = self.git("checkout", "production")
        self.assertNotIn(code_merge, self.git("rev-list", "--first-parent", "HEAD").splitlines())
        self.assertEqual(self.git("merge-base", "--is-ancestor", code_merge, "production"), "")
        as_built = self.as_built_commit()
        snapshot = self.save_fixture("integration")
        for merge_production, unmerged_code, side_docs, missing_main in (
                (False, False, False, False), (True, False, False, False), (True, True, False, False),
                (False, False, True, False), (False, False, False, True)):
            with self.subTest(merge_production=merge_production, unmerged_code=unmerged_code,
                              side_docs=side_docs, missing_main=missing_main):
                self.restore_fixture(snapshot)
                closing = as_built
                held_commit = closing
                if unmerged_code:
                    closing = self.checkpoint(content="code after the as-built commit\n")
                if side_docs:
                    _ = self.git("checkout", "-b", "side-phase", f"{closing}^", cwd=self.unit)
                    side = self.checkpoint("docs/side.md", "unmerged side phase\n",
                                           subject="checkpoint(beta): side phase", push=False)
                    held_commit = side
                    _ = self.git("checkout", "alpha-branch", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge side phase after as-built", side, cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                if merge_production:
                    _ = self.git("fetch", "origin", "production", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge production after as-built",
                                 "origin/production", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                if missing_main:
                    _ = self.push_main_change("docs/main.md", "independent main change\n")
                    _ = self.git("fetch", "origin", "main", cwd=self.unit)
                    _ = self.git("merge", "--no-ff", "-m", "Merge main after as-built", "origin/main", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                    closing = self.git("rev-parse", "HEAD", cwd=self.unit)
                    _ = self.git("update-ref", "-d", "refs/remotes/origin/main")
                (self.state / "events.jsonl").unlink()
                result = self.run_checkpoint(closing, "--as-built", review=False)
                if unmerged_code or side_docs:
                    subject = self.git("show", "-s", "--format=%s", held_commit)
                    self.assert_stopped_before_merge(result, "held", f"unmerged commit {held_commit[:12]}: {subject}")
                    self.assertIn(f"wait for {held_commit[:12]} to merge, then resend the as-built",
                                  result.process.stdout)
                else:
                    self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                    self.assertIn("test: ok — shrink and as-built have no package tests", result.process.stdout)
                    tree = self.git("ls-tree", "-r", "--name-only", "HEAD")
                    self.assertIn("docs/as-built/alpha.md", tree)
                    self.assertNotIn("docs/plans/alpha.md", tree)
                    self.assertRegex(self.git("log", "-1", "--format=%s"), r"^Merge alpha phase \S+ as-built \(")

    def duplicate_shrink_on_unit_branch(self) -> str:
        plan = "docs/plans/alpha.md"
        subject = "shrink(alpha): phase 43"
        initial = "Phase 43 is open.\n\n# Schedule\n\nReview the plan.\n\n# Phase 44\n"
        base = self.checkpoint(plan, initial, subject="Add the plan", push=False)
        _ = self.git("merge", "--ff-only", base)
        _ = self.git("merge", "--ff-only", base, cwd=self.promote)
        shortened = initial.replace("Phase 43 is open.", "Phase 43 is complete.")
        original = self.checkpoint(plan, shortened, subject=subject, push=False)
        _ = self.git("merge", "--no-ff", "-m", "Merge the first shrink", original, cwd=self.promote)
        _ = self.git("push", "origin", "main", "production")
        _ = self.push_main_change("src/alpha.txt", "main changes this file\n")
        _ = self.git("reset", "--hard", base, cwd=self.unit)
        duplicate = self.checkpoint(plan, shortened, subject=subject + " again", push=False)
        self.assertEqual(self.git("merge-base", original, duplicate), base)
        self.assertEqual(self.git("diff", original, duplicate), "")
        return duplicate

    def test_shrink_scope_accepts_an_empty_diff_already_on_main(self) -> None:
        shrink = self.duplicate_shrink_on_unit_branch()
        _ = self.git("fetch", "origin", "main")
        _ = self.git("merge", "--no-ff", "-m", "Bring main into production", "origin/main")
        _ = self.git("push", "origin", "production")
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        before = self.git("rev-parse", "HEAD^{tree}")
        main = self.git("rev-parse", "main", cwd=self.origin)
        _ = self.git("update-ref", "refs/heads/main", f"{shrink}^1", cwd=self.origin)
        held = self.run_checkpoint(shrink, "--shrink", phase="43", review=False)
        self.assertEqual(held.process.returncode, 1, held.process.stdout + held.process.stderr)
        self.assertIn("scope: held — shrink paths must be", held.process.stdout)
        _ = self.git("update-ref", "refs/heads/main", main, cwd=self.origin)

        result = self.run_checkpoint(shrink, "--shrink", phase="43", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("scope: ok — 0 changed paths", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "origin/production^{tree}"), before)
        self.assertEqual(self.git("rev-parse", "origin/production^2"), shrink)

    def test_shrink_ancestry_accepts_a_duplicate_shrink_on_another_branch(self) -> None:
        duplicate = self.duplicate_shrink_on_unit_branch()
        plan = "docs/plans/alpha.md"
        content = (self.unit / plan).read_text() + "\nPhase 44 is complete.\n"
        closing = self.checkpoint(plan, content, subject="shrink(alpha): phase 44")
        self.assertEqual(self.git("rev-parse", f"{closing}^"), duplicate)
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("ancestry: ok", result.process.stdout)

    def test_shrink_ancestry_accepts_a_duplicate_with_a_production_only_parent(self) -> None:
        duplicate = self.duplicate_shrink_on_unit_branch()
        _ = self.git("reset", "--hard", f"{duplicate}^", cwd=self.unit)
        parent = self.checkpoint("src/beta.txt", "production work\n", subject="Update production", push=False)
        _ = self.git("merge", "--ff-only", parent)
        _ = self.git("push", "origin", "production")
        _ = self.git("cherry-pick", duplicate, cwd=self.unit)
        plan = "docs/plans/alpha.md"
        content = (self.unit / plan).read_text() + "\nPhase 44 is complete.\n"
        closing = self.checkpoint(plan, content, subject="shrink(alpha): phase 44")
        self.assertEqual(self.git("rev-list", "main..production", cwd=self.origin), parent)

        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("ancestry: ok", result.process.stdout)

    def test_shrink_ancestry_holds_on_content_after_a_duplicate_shrink(self) -> None:
        _ = self.duplicate_shrink_on_unit_branch()
        subject = "Add pending work"
        pending = self.checkpoint("src/beta.txt", "pending work\n", subject=subject, push=False)
        closing = self.checkpoint("docs/plans/alpha.md", "phase 44 complete\n", subject="shrink(alpha): phase 44")
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assert_stopped_before_merge(result, "held", f"ancestry: held — unmerged commit {pending[:12]}: {subject}")
        self.assertIn(f"wait for {pending[:12]} to merge, then resend the shrink", result.process.stdout)

    def test_shrink_ancestry_holds_on_conflict_after_a_duplicate_shrink(self) -> None:
        _ = self.duplicate_shrink_on_unit_branch()
        subject = "Change a line that main changed"
        pending = self.checkpoint("src/alpha.txt", "branch changes this file\n", subject=subject, push=False)
        closing = self.checkpoint("docs/plans/alpha.md", "phase 44 complete\n", subject="shrink(alpha): phase 44")
        result = self.run_checkpoint(closing, "--shrink", phase="44", review=False)
        self.assert_stopped_before_merge(result, "held", f"ancestry: held — unmerged commit {pending[:12]}: {subject}")
        self.assertIn(f"wait for {pending[:12]} to merge, then resend the shrink", result.process.stdout)

    def test_checkpoint_merges_into_its_staff_parent_and_ignores_unavailable_worktrees(self) -> None:
        checkpoint = self.checkpoint()
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            row = unit_membership("example", "retired")
            _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.root / "removed"), expected=row.worktree)
            _ = unit_membership("example", "standby")
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), checkpoint)

        with tempfile.TemporaryDirectory(dir=os.environ["ZONE_STATE"]) as temporary:
            snapshot = Path(temporary) / "snapshot"
            _ = shutil.copytree(self.root, snapshot)
            histories: dict[bool, tuple[Path, str, str, str, str]] = {}
            for outcome in ("green", "red", "conflict", "resume", "moving-green", "moving-red"):
                with self.subTest(main=outcome):
                    conflict = outcome == "conflict"
                    if conflict in histories:
                        prepared, main, checkpoint, before, origin_tip = histories[conflict]
                        self.restore_fixture(prepared)
                    else:
                        self.restore_fixture(snapshot)
                        (self.state / "events.jsonl").unlink()
                        relative = "src/alpha.txt" if outcome == "conflict" else "crates/main-proof/Cargo.toml"
                        content = "main side\n" if outcome == "conflict" else '[package]\nname = "main-proof"\nversion = "0.1.0"\n'
                        main = self.push_main_change(relative, content)
                        checkpoint = self.checkpoint(content="later unit change\n")
                        before = self.git("rev-parse", "HEAD")
                        origin_tip = self.git("rev-parse", "production", cwd=self.origin)
                        histories[conflict] = self.save_fixture("main"), main, checkpoint, before, origin_tip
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
with (state / "tested-locks").open("a") as output:
    output.write(lock_state + "\\n")
with (state / "tested-tips").open("a") as output:
    output.write(tip + "\\n")
if name == "checkpoint-test" and (state / "move-main").exists() and not (state / "moved-main").exists():
    writer = Path((state / "move-main").read_text())
    manifest = writer / "crates/later-main/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[package]\\nname = "later-main"\\nversion = "0.1.0"\\n')
    for args in (["add", "crates/later-main"], ["commit", "-m", "Main moves during checkpoint tests"], ["push", "origin", "main"]):
        subprocess.run(["git", *args], cwd=writer, check=True, capture_output=True)
    moved = subprocess.run(["git", "rev-parse", "HEAD"], cwd=writer, check=True, capture_output=True, text=True).stdout.strip()
    (state / "moved-main").write_text(moved)
if (state / "second-red").exists() and (state / "moved-main").exists():
    moved = (state / "moved-main").read_text()
    if subprocess.run(["git", "merge-base", "--is-ancestor", moved, tip]).returncode == 0:
        raise SystemExit(1)
raise SystemExit(1 if (state / "red").exists() else 0)
'''
                    for name in ("checkpoint-test", "verify.sh"):
                        self.executable(self.bin / name, observer)
                    if outcome == "red":
                        _ = (self.state / "red").touch()
                    if outcome.startswith("moving-"):
                        _ = (self.state / "move-main").write_text(str(self.root / "main-fix-writer"))
                    if outcome == "moving-red":
                        _ = (self.state / "second-red").touch()
                    if outcome == "resume":
                        _ = self.git("merge", "--no-ff", "-m", "Merge interrupted checkpoint", checkpoint)
                    result = self.run_checkpoint(checkpoint, phase="3")
                    tips: list[str] = []
                    if outcome != "conflict":
                        observed = list(zip((self.state / "tested-tips").read_text().splitlines(),
                                            (self.state / "tested-locks").read_text().splitlines()))
                        # The base check of a red runs on a tip without the checkpoint; the red outcomes alone have one.
                        held = [pair for pair in observed if merge_checkpoint.git(
                            self.checkout, "merge-base", "--is-ancestor", checkpoint, pair[0]).returncode == 0]
                        self.assertEqual(len(held) < len(observed), outcome in ("red", "moving-red"))
                        tips = [tip for tip, _ in held]
                        self.assertEqual([lock for _, lock in held], ["free" if tip == tips[0] else "held" for tip in tips])
                    if outcome.startswith("moving-"):
                        moved = (self.state / "moved-main").read_text()
                        self.assertEqual(len(set(tips)), 2)
                        self.assertNotEqual(merge_checkpoint.git(self.checkout, "merge-base", "--is-ancestor", moved, tips[0]).returncode, 0)
                        self.assertEqual(self.git("merge-base", "--is-ancestor", moved, tips[-1]), "")
                        self.assertIn(["test", "later-main"], self.events("verify.sh"))
                        if outcome == "moving-red":
                            # The moved main is red without the checkpoint too, so the checkpoint waits.
                            self.assertIn("red: held", result.process.stdout)
                            self.assertIn("merge director: package later-main, merge test 1 red on base ", result.process.stdout)
                            self.assertEqual(self.git("rev-parse", "HEAD"), before)
                        else:
                            self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tips[-1])
                    elif outcome == "conflict":
                        self.assertIn("push: held — origin/main conflicts: src/alpha.txt", result.process.stdout)
                        self.assertIn("merge origin/main into the merge branch, resolve the conflict, and run the push again",
                                      result.process.stdout)
                        self.assertEqual(self.events("checkpoint-test"), [])
                        self.assertEqual(self.git("rev-parse", "HEAD"), before)
                    else:
                        self.assertEqual(len(set(tips)), 1)
                        self.assertEqual(self.git("merge-base", "--is-ancestor", main, tips[0]), "")
                        self.assertEqual(self.git("merge-base", "--is-ancestor", checkpoint, tips[0]), "")
                        self.assertIn(["test", "main-proof"], self.events("verify.sh"))
                        if outcome == "red":
                            # The fixture is red on every tree, so the base check holds the checkpoint.
                            self.assertIn("red: held", result.process.stdout)
                            self.assertIn("send alpha: your checkpoint adds no red", result.process.stdout)
                            self.assertEqual(self.git("rev-parse", "HEAD"), before)
                        else:
                            self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tips[0])
                    if outcome in ("red", "conflict", "moving-red"):
                        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
                        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), origin_tip)
                        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_staff_parent_authorizes_a_checkpoint_in_the_units_repository(self) -> None:
        parent = self.root / "cargo-liner"
        parent_origin = self.root / "cargo-liner.git"
        parent_doc = parent / "cargo-liner-production.md"
        parent.mkdir()
        _ = self.git("init", "--bare", str(parent_origin), cwd=self.root)
        _ = self.git("init", "-b", "production", cwd=parent)
        with (parent / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{parent_doc.name}\n")
        _ = self.git("commit", "--allow-empty", "-m", "Parent repository", cwd=parent)
        _ = self.git("remote", "add", "origin", str(parent_origin), cwd=parent)
        _ = self.git("push", "origin", "production", "production:main", cwd=parent)
        foreign_commit = self.git("rev-parse", "HEAD", cwd=parent)
        destination = self.root / "sdlc-checkout"
        repo_branch = "sdlc-merge"
        _ = self.git("worktree", "add", "-b", repo_branch, str(destination), "production")
        _ = self.git("push", "-u", "origin", repo_branch, cwd=destination)
        destination_before = self.git("rev-parse", "HEAD", cwd=destination)
        snapshot = self.save_fixture("parent")
        for outcome in ("parent commit", "detached checkout", "test policy", "push", "promotion", "overlap", "batch"):
            with self.subTest(outcome=outcome):
                self.restore_fixture(snapshot)
                repo_text = self.doc.read_text()
                parent_text = repo_text.replace(str(self.checkout), str(parent))
                if outcome == "detached checkout":
                    _ = self.git("checkout", "--detach", cwd=destination)
                if outcome == "test policy":
                    parent_text = parent_text.replace("`checkpoint-test`", "`checkpoint-test parent-policy`")
                    repo_text = repo_text.replace("`checkpoint-test`", "`checkpoint-test repo-policy`")
                    repo_text += "- **Known flakes:** `proof`\n- **Known flaky tests:** `fixture_flake`\n"
                    self.executable(self.bin / "checkpoint-test", STUB + '''
if "-E" not in args:
    print("    FAIL [  0.1s] (1/1) proof fixture_flake")
    print(" Summary [   0.100s] 1 test run: 0 passed, 1 failed, 0 skipped")
    print("    FAIL [  0.1s] (1/1) proof fixture_flake")
    raise SystemExit(1)
''')
                    _ = (self.state / "fail-once-test-proof").touch()
                    checkpoint = self.checkpoint("crates/proof/Cargo.toml",
                                                 '[package]\nname = "proof"\nversion = "0.1.0"\n')
                elif outcome in ("promotion", "batch"):
                    checkpoint = self.checkpoint(subject="alpha work\n\n"
                                                 + "Change-Review: Alpha result | Read | Proof | image 012345abcdef")
                else:
                    checkpoint = self.checkpoint()
                if outcome == "push":
                    parent_text = parent_text.replace("Push:** git", "Push:** validate_and_push")
                if outcome in ("promotion", "batch"):
                    parent_install = self.root / "parent-installed"
                    _ = self.git("clone", "-b", "main", str(parent_origin), str(parent_install), cwd=self.root)
                    parent_text += f"- **Promote:** {parent_install}\n"
                    repo_text += f"- **Promote:** {self.promote}\n"
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    parent_text += f"- **Change review:** `{review_dir / 'change-review - cargo-liner.md'}`\n"
                    if outcome == "promotion":
                        repo_text += f"- **Change review:** `{review_dir / 'change-review - sdlc.md'}`\n"
                self.doc = destination / self.doc.name
                _ = self.doc.write_text(repo_text)
                _ = parent_doc.write_text(parent_text)
                parent_row = recorded_showrunner("cargo-liner", parent_doc)
                owner = showrunners.owner_for("example")
                _ = staff.set_doc(owner.id, staff.LiveDoc(local_machine(), self.doc))
                _ = staff.rename(owner.id, "sdlc")
                alpha = unit_membership("sdlc", "alpha")
                _ = staff.move(alpha.id, staff.ReportsTo(parent_row.id))
                if outcome == "overlap":
                    foreign_worktree = self.root / "foreign-beta"
                    _ = self.git("worktree", "add", "-b", "beta-branch", str(foreign_worktree), cwd=parent)
                    self.write(foreign_worktree, ".unit.toml",
                               'plan = "docs/plans/beta.md"\nresponsibilities = []\n')
                    self.write(foreign_worktree, "src/alpha.txt", "an unrelated change\n")
                    beta = unit_membership("sdlc", "beta")
                    _ = staff.set_worktree(beta.id, staff.PresentWorktree(local_machine(), foreign_worktree),
                                           expected=beta.worktree)
                    same_repo = unit_membership("sdlc", "same-repo")
                    _ = staff.set_worktree(same_repo.id, staff.PresentWorktree(local_machine(), self.other),
                                           expected=same_repo.worktree)
                    self.write(self.other, "src/alpha.txt", "a change in the destination repo\n")

                if outcome == "parent commit":
                    result = self.run_checkpoint(foreign_commit, "--production", "sdlc")
                    self.assert_stopped_before_merge(result, "failed", f"commit {foreign_commit} is absent")
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), destination_before)
                    continue
                if outcome == "batch":
                    self.write(self.other, "src/beta.txt", "local batch item\n")
                    _ = self.git("add", "src/beta.txt", cwd=self.other)
                    _ = self.git("commit", "-m", "beta work",
                                 "-m", "Change-Review: none — batch fixture", cwd=self.other)
                    _ = self.git("push", "origin", "beta-branch", cwd=self.other)
                    beta_tip = self.git("rev-parse", "HEAD", cwd=self.other)
                    flags = ("--started", STARTED, "--review-trial", TRIAL, "--delivers", DELIVERS)
                    batch = self.root / "batch.txt"
                    self.env["GATE_STATE_DIR"] = str(self.root / "gate-state")
                    lines: list[str] = []
                    with mock.patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                        for unit, commit in (("beta", beta_tip), ("alpha", checkpoint)):
                            label = f"{unit} 2"
                            invocation = shlex.join((unit, "2", commit, *flags))
                            land_queue.add(label, invocation=invocation, destination="sdlc", branch=repo_branch,
                                           policy="all")
                            land_queue.approve(label, commit, by="producer")
                            lines.append(invocation)
                    _ = batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    result = self.invoke(["--production", "sdlc", "--batch", str(batch)])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    landed = self.git("rev-parse", repo_branch, cwd=self.origin)
                    self.assertEqual(self.git("rev-parse", f"{landed}^2", cwd=self.origin), checkpoint)
                    self.assertEqual(self.git("rev-parse", f"{landed}^1^2", cwd=self.origin), beta_tip)
                    self.assertIn("beta phase 2", (destination / "production.log").read_text())
                    self.assertIn("alpha phase 2", (parent / "production.log").read_text())
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    self.assertIn("Alpha result", (review_dir / "change-review - cargo-liner.md").read_text())
                    continue
                result = self.run_checkpoint(checkpoint, "--production", "sdlc")
                if outcome == "detached checkout":
                    self.assert_stopped_before_merge(result, "failed", "the Git checkout has a detached HEAD")
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), destination_before)
                    continue
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                if outcome == "push":
                    self.assertEqual(self.events("validate_and_push.sh"), [])
                landed = self.git("rev-parse", repo_branch, cwd=self.origin)
                self.assertEqual(self.git("rev-parse", f"{landed}^2", cwd=self.origin), checkpoint)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), landed)
                self.assertEqual(self.git("rev-parse", "HEAD"), destination_before)
                self.assertEqual(self.git("rev-parse", "production", cwd=parent_origin), foreign_commit)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=parent), foreign_commit)
                parent_log = (parent / "production.log").read_text()
                self.assertIn(landed, parent_log)
                self.assertFalse((destination / "production.log").exists())
                if outcome == "test policy":
                    self.assertEqual(self.events("checkpoint-test"),
                                     [["repo-policy"], ["repo-policy", "-E", "test(=fixture_flake)"]])
                    self.assertIn("known flake proof", parent_log)
                    self.assertIn("known flaky tests fixture_flake", parent_log)
                if outcome == "promotion":
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.promote), landed)
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), landed)
                    self.assertEqual(self.git("rev-parse", "main", cwd=parent_origin), foreign_commit)
                    review_dir = Path(self.env["HOME"]) / "rust/hanadocs/change-review"
                    self.assertIn("Alpha result", (review_dir / "change-review - cargo-liner.md").read_text())
                    self.assertFalse((review_dir / "change-review - sdlc.md").exists())
                if outcome == "overlap":
                    self.assertNotIn("beta:", result.process.stdout)
                    self.assertIn("other units: ok — same-repo: src/alpha.txt", result.process.stdout)

    def test_failed_push_preserves_the_merge_branches_unpublished_tip(self) -> None:
        rust_file = "src/alpha.rs"
        validation_failures = {
            "validation": ("rustfmt", f"error: expected a closing delimiter\n --> {rust_file}:2:5"),
            "validation rollback": ("rustfmt", f"error: formatter failed\n --> {rust_file}:2:5"),
            "long diagnostic": ("rustfmt", "error: " + "unexpected closing delimiter in this block; " * 12
                                + f"\n --> {rust_file}:2:5"),
            # rustfmt names the absolute path in the validation copy.
            "rustfmt missing module": ("rustfmt", "Error writing files: failed to resolve mod `alpha`: "
                                       + f"@CWD@/{rust_file} does not exist"),
            "cargo-mend warning": ("cargo-mend", f"warning: unused variable\n --> {rust_file}:2:5"),
            "git fatal": ("direct push to production", "fatal: the remote end hung up unexpectedly"),
            "branch moved": ("direct push to production", "merge branch moved during validation"),
        }
        histories: dict[bool, tuple[Path, str, str, str]] = {}
        for failure in ("push", "final-fetch", "gate-base-fetch", "gate-base-ref", *validation_failures):
            with self.subTest(failure=failure):
                step, diagnostic = validation_failures.get(failure, ("", ""))
                validation = f"!!! VALIDATION FAILED at step: {step} !!!" if step and not step.startswith("direct push") else ""
                progress = "still waiting for memory (47 min): place 8 in line"
                if failure in ("cargo-mend warning", "branch moved"):
                    self.restore_fixture(self.fixture_snapshot)
                    self.push = "validate_and_push"
                    self.production_doc()
                    sha = self.checkpoint(rust_file, push=False)
                    push_log = self.root / f"merge_{sha[:7]}_push.log"
                    _ = push_log.write_text(f"=== STEP: {step} ===\n{diagnostic}\n{validation}\n{progress}\n")
                    args = merge_checkpoint.checkpoint_parser().parse_args([
                        "--production", "example", "alpha", "2", sha, "--started", STARTED,
                        "--review-trial", TRIAL, "--delivers", DELIVERS,
                    ])
                    stream = StringIO()
                    with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(stream):
                        request = merge_checkpoint.request_from(args)
                        with push_log.open() as lines:
                            error = merge_checkpoint.validation_push_failure(self.checkout, push_log, 1, lines)
                        status = merge_checkpoint.report_validation_push_stop(error, ((request, (rust_file,)),))
                    self.assertEqual(status, 1, stream.getvalue())
                    self.assert_push_diagnostic(failure, diagnostic, validation, progress, push_log, stream.getvalue(), rust_file)
                    continue
                missing_module = failure == "rustfmt missing module"
                if missing_module in histories:
                    snapshot, before, remote, main = histories[missing_module]
                    self.restore_fixture(snapshot)
                else:
                    self.restore_fixture(self.fixture_snapshot)
                    if failure == "rustfmt missing module":
                        self.write(self.checkout, rust_file, "fn work() {}\n")
                        _ = self.git("add", rust_file)
                        _ = self.git("commit", "-m", "Add alpha module",
                                     "-m", "Change-Review: none — Rust module fixture")
                        _ = self.git("merge", "--ff-only", self.git("rev-parse", "HEAD"), cwd=self.unit)
                    self.write(self.checkout, "local-only.txt", "local commit must survive\n")
                    _ = self.git("add", "local-only.txt")
                    _ = self.git("commit", "-m", "local merge branch work not on origin")
                    before = self.git("rev-parse", "HEAD")
                    remote = self.git("rev-parse", "origin/production")
                    self.assertNotEqual(before, remote)
                    main = self.push_main_change("main-only.txt", "independent main work\n")
                    histories[missing_module] = self.save_fixture("unpublished"), before, remote, main
                if failure == "rustfmt missing module":
                    _ = self.git("rm", rust_file, cwd=self.unit)
                    _ = self.git("commit", "-m", "Remove alpha module",
                                 "-m", "Change-Review: none — Rust module fixture", cwd=self.unit)
                    checkpoint = self.git("rev-parse", "HEAD", cwd=self.unit)
                    _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                else:
                    checkpoint = self.checkpoint(rust_file if step else "src/alpha.txt")
                showrunner = self.showrunner_state()
                if failure in ("gate-base-fetch", "gate-base-ref"):
                    arguments = (("fetch", "--no-prune", "--no-write-fetch-head", "origin",
                                  "+refs/heads/production:refs/remotes/origin/production",
                                  "+refs/heads/main:refs/remotes/origin/main")
                                 if failure == "gate-base-fetch" else ("rev-parse", "refs/remotes/origin/production"))
                    original_git = merge_checkpoint.git

                    def fail_preparation(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                        if checkout == self.checkout and args == arguments:
                            return subprocess.CompletedProcess(["git", *args], 1, "", "fixture gate preparation failed")
                        return original_git(checkout, *args)

                    with mock.patch.object(merge_checkpoint, "git", side_effect=fail_preparation) as commands:
                        stopped = self.run_checkpoint(checkpoint).process
                    self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                    self.assertIn("gate checkout: failed — stderr: fixture gate preparation failed", stopped.stdout)
                    self.assertFalse(any(call.args[1] in ("push", "ls-remote") for call in commands.call_args_list))
                    self.assertEqual(self.events("checkpoint-test"), [])
                    self.assertEqual(self.showrunner_state(), showrunner)
                    self.assertEqual(self.git("status", "--porcelain"), "")
                    self.assertEqual((self.checkout / "local-only.txt").read_text(), "local commit must survive\n")
                    self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), remote)
                    self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main)
                    continue
                if failure == "push":
                    hook = self.origin / "hooks/pre-receive"
                    _ = hook.write_text("#!/bin/sh\nexit 1\n")
                    hook.chmod(0o755)
                elif step:
                    self.push = "validate_and_push"
                    self.production_doc()
                    formatter_edit = (f"Path({rust_file!r}).write_text('partial formatter edit\\n')\n"
                                      if failure == "validation rollback" else "")
                    self.executable(self.bin / "validate_and_push.sh", STUB + f"""
print("=== STEP: {step} ===", flush=True)
{formatter_edit}print({diagnostic!r}.replace("@CWD@", os.getcwd()), flush=True)
print({validation!r}, flush=True)
print({progress!r}, file=sys.stderr, flush=True)
raise SystemExit(1)
""")
                else:
                    real_git = shutil.which("git")
                    self.executable(self.bin / "checkpoint-test", STUB + '''
import subprocess
tip = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
(state / "tested-tip").write_text(tip)
''')
                    assert real_git is not None
                    # A shell wrapper: each git call of the checkpoint passes through it, and sh starts fast.
                    self.executable(self.bin / "git", f'''#!/bin/sh
if [ "$#" -ge 3 ] && [ -e "$CHECKPOINT_TEST_STATE/tested-tip" ]; then
    eval "first=\\${{$(($# - 2))}} second=\\${{$(($# - 1))}} third=\\${{$#}}"
    if [ "$first" = fetch ] && [ "$second" = origin ] && [ "$third" = +refs/heads/main:refs/remotes/origin/main ]; then
        echo "fixture final fetch failed" >&2
        exit 1
    fi
fi
exec {shlex.quote(real_git)} "$@"
''')
                result = self.run_checkpoint(checkpoint)
                self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
                self.assertIn("push: failed", result.process.stdout)
                if step:
                    push_log = self.root / "scratch" / f"merge_{checkpoint[:7]}_push.log"
                    self.assert_push_diagnostic(failure, diagnostic, validation, progress, push_log, result.process.stdout, rust_file)
                    logged = f"=== STEP: {step} ===\n{diagnostic}\n{validation}\n{progress}\n"
                    self.assertRegex(push_log.read_text(), "[^\n]+".join(map(re.escape, logged.split("@CWD@"))))
                    if failure == "validation rollback":
                        # The partial formatter edit stays in the validation copy.
                        self.assertFalse((self.checkout / rust_file).exists())
                if failure == "final-fetch":
                    self.assertIn("test: ok", result.process.stdout)
                    self.assertIn("fixture final fetch failed", result.process.stdout)
                    tested_tip = (self.state / "tested-tip").read_text()
                    self.assertEqual(self.git("merge-base", "--is-ancestor", checkpoint, tested_tip), "")
                    self.assertEqual(self.git("merge-base", "--is-ancestor", main, tested_tip), "")
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual((self.checkout / "local-only.txt").read_text(), "local commit must survive\n")
                self.assertEqual(self.git("rev-parse", "refs/heads/production", cwd=self.origin), remote)
                self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), main)

    def assert_push_diagnostic(self, failure: str, diagnostic: str, validation: str, progress: str,
                               push_log: Path, output: str, rust_file: str) -> None:
        summary = (f"Error writing files: failed to resolve mod `alpha`: {rust_file} does not exist"
                   if failure == "rustfmt missing module" else diagnostic.splitlines()[0])
        cause = " ".join(part for part in (validation, summary) if part)
        if failure == "long diagnostic":
            stop = output[output.index("push: failed — "):].splitlines()[0]
            self.assertTrue(stop.startswith(f"push: failed — {validation} error: unexpected closing"), stop)
            self.assertTrue(stop.endswith(f" — log {push_log}"), stop)
            self.assertNotIn(summary, stop)
        else:
            self.assertIn(f"push: failed — {cause} — log {push_log}",
                          output)
        self.assertNotIn(progress, output)
        notices = [line for line in output.splitlines() if line.startswith("send ")]
        if failure in ("git fatal", "branch moved"):
            self.assertEqual(notices, ["send alpha: the showrunner will inspect the failed command"])
        else:
            self.assertEqual(notices, [f"send alpha: repair the push failure in {rust_file} "
                                       + "and send a new checkpoint"])

if __name__ == "__main__":
    _ = unittest.main()
