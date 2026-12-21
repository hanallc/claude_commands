"""Merge checkpoint tests for second origin."""
from __future__ import annotations

from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (
    fixture_runtime_id, isolated_staff_file, unit_membership, recorded_showrunner,
)
from scripts.production import staff
import shlex
import unittest
from contextlib import nullcontext
from unittest import mock
from pathlib import Path
from typing import final
from scripts.direct import phase_reservation
from scripts.production import showrunners
from scripts.production.checkpoint_merge_test_support import CheckpointMergeFixture
from scripts.production.checkpoint_run_test_support import set_up_checkpoint_merge


def setUpModule() -> None:
    set_up_checkpoint_merge()


@final
class MergeCheckpointTests(CheckpointMergeFixture):
    # List 2628: four tests of about six cases each, so one test stays far under the direct-test time limit.
    def test_checkpoint_on_second_origin_branch_with_a_branch_owner(self) -> None:
        self.assert_second_origin_branch("live-owner", "recorded-unit", "staff-owner", "separate-rebase",
                                         "linked-rebase", "linked-worktree")

    def test_checkpoint_on_second_origin_branch_with_a_named_phase_or_main(self) -> None:
        self.assert_second_origin_branch("ancestor", "explicit-phase", "reused-name", "direct-main", "direct-extra",
                                         "local-only")

    def test_checkpoint_on_second_origin_branch_with_a_moved_branch(self) -> None:
        self.assert_second_origin_branch("suffix-only", "equal-patch", "merge-branch", "enrolled-merge-branch", "moved",
                                         "local-moved")

    def test_checkpoint_on_second_origin_branch_with_no_landing_or_promotion(self) -> None:
        self.assert_second_origin_branch("unlanded", "local-unlanded", "delete-failed", "unresolved production",
                                         "no-promotion")

    def assert_second_origin_branch(self, *outcomes: str) -> None:
        """The checkpoint on a second origin branch merges, and the branch is named or cleaned for each outcome."""
        suffix_ref = "refs/heads/archive/refs/heads/alpha-phase"
        branches: dict[bool, tuple[Path, str, str]] = {}
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                direct_main = outcome in ("direct-main", "direct-extra")
                target = self.checkout
                promote = self.promote
                if direct_main in branches:
                    snapshot, sha, later = branches[direct_main]
                    self.restore_fixture(snapshot)
                else:
                    self.restore_fixture(self.fixture_snapshot)
                    if direct_main:
                        _ = self.git("switch", "--detach", "main", cwd=promote)
                        _ = self.git("switch", "main")
                        _ = self.doc.write_text(self.doc.read_text().replace(
                            "- **Merge branch:** `production`", "- **Merge branch:** `main`") + "\n- **Promote:** none\n")
                    _ = self.git("checkout", "-b", "alpha-phase", cwd=self.unit)
                    sha = self.checkpoint(push=False)
                    # The request can name a commit before the branch tip.
                    later = self.checkpoint("outside.txt", "later work\n", push=False)
                    _ = self.git("push", "origin", "alpha-phase", cwd=self.unit)
                    branches[direct_main] = self.save_fixture("phase"), sha, later
                self.record_cleanup_branch("alpha-phase")
                if outcome not in ("equal-patch", "unlanded", "direct-extra"):
                    _ = self.git("update-ref", "refs/heads/alpha-phase", sha, cwd=self.origin)
                if outcome != "live-owner":
                    _ = self.git("checkout", "alpha-branch", cwd=self.unit)
                    if outcome != "local-unlanded":
                        local_tip = later if outcome == "direct-extra" else sha
                        _ = self.git("update-ref", "refs/heads/alpha-phase", local_tip)
                if outcome == "recorded-unit":
                    self.record_cleanup_branch("alpha-phase", tree=self.unit)
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.unit), "alpha-branch")
                if outcome == "explicit-phase":
                    explicit = self.root / "checkout-selected-by-the-phase"
                    _ = self.git("worktree", "add", "--detach", str(explicit), sha)
                    self.record_cleanup_branch("alpha-phase", tree=explicit)
                    self.record_cleanup_branch("archive")
                    for folder in (self.checkout, self.origin):
                        _ = self.git("update-ref", "refs/heads/archive", sha, cwd=folder)
                    phase_run = self.root / "unit-runs" / "alpha-run"
                    phase = phase_reservation.phase_directory(phase_run, "2")
                    phase.mkdir(parents=True)
                    self.write(phase, phase_reservation.WORKTREE_FILE, str(explicit) + "\n")
                    _ = staff.set_run(unit_membership("example", "alpha").id, staff.OpenRun(phase_run))
                if outcome == "staff-owner":
                    _ = self.git("switch", "alpha-phase", cwd=self.other)
                if outcome == "separate-rebase":
                    separate = self.root / "separate"
                    _ = self.git("clone", "-b", "beta-branch", str(self.origin), str(separate))
                    with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
                        owner = unit_membership("example", "beta")
                        _ = staff.set_worktree(owner.id, staff.PresentWorktree(local_machine(), separate),
                                               expected=owner.worktree)
                    (separate / ".git/rebase-merge").mkdir()
                    self.write(separate, ".git/rebase-merge/head-name", "refs/heads/alpha-phase\n")
                    _ = self.git("update-ref", "refs/heads/alpha-phase", sha, cwd=separate)
                if outcome == "linked-rebase":
                    linked = self.root / "rebasing"
                    _ = self.git("worktree", "add", "--detach", str(linked), sha)
                    git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=linked))
                    (git_dir / "rebase-merge").mkdir()
                    self.write(git_dir, "rebase-merge/head-name", "refs/heads/alpha-phase\n")
                if outcome == "linked-worktree":
                    _ = self.git("worktree", "add", str(self.root / "unregistered"), "alpha-phase")
                if outcome in ("local-only", "suffix-only"):
                    suffix = f"git update-ref {suffix_ref} {sha}\n" if outcome == "suffix-only" else ""
                    self.executable(self.origin / "hooks/post-receive", "#!/bin/sh\n"
                        + 'while read old new ref; do\n'
                        + 'if [ "$ref" = refs/heads/main ]; then\n'
                        + 'git update-ref -d refs/heads/alpha-phase\n'
                        + suffix
                        + 'fi\ndone\n')
                if outcome == "equal-patch":
                    _ = self.git("cherry-pick", later, cwd=self.promote)
                    _ = self.git("push", "origin", "main", cwd=self.promote)
                if outcome == "ancestor":
                    # A producer's launch folder is not a checkout; it keeps no branch.
                    (self.root / "producer-folder").mkdir()
                    _ = staff.ensure("producer", name="dwight", runtime_id=fixture_runtime_id("dwight"),
                                     worktree=staff.PresentWorktree(local_machine(), self.root / "producer-folder"))
                if outcome == "merge-branch":
                    other = self.root / "other-integration"
                    _ = self.git("worktree", "add", str(other), "alpha-phase")
                    doc = other / "other-production.md"
                    _ = doc.write_text("# Other production\n")
                    _ = recorded_showrunner("other", doc)
                if outcome == "unresolved production":
                    doc = self.root / "unresolved-production.md"
                    _ = doc.write_text("# Unresolved production\n")
                    _ = recorded_showrunner("unresolved", doc)
                if outcome == "enrolled-merge-branch":
                    _ = self.git("switch", "--detach", "main", cwd=self.promote)
                    _ = self.git("switch", "main")
                    other = self.root / "other-integration"
                    _ = self.git("worktree", "add", str(other), "alpha-phase")
                    live = self.checkout / "docs/plans/other-production-live.md"
                    self.write(self.checkout, str(live.relative_to(self.checkout)),
                               f"- **Merge checkout:** `{other}`\n")
                    _ = recorded_showrunner("other", live, log=Path("other.log"))
                    target = self.root / "integration"
                    _ = self.git("worktree", "add", str(target), "production")
                    source = self.doc
                    self.doc = target / source.name
                    _ = self.doc.write_text(source.read_text())
                    _ = staff.set_doc(showrunners.owner_for("example").id, staff.LiveDoc(local_machine(), self.doc))
                    promote = self.checkout
                if outcome in ("moved", "local-moved"):
                    destination = f"--git-dir={shlex.quote(str(self.origin))} " if outcome == "moved" else ""
                    self.executable(self.checkout / ".git/hooks/pre-push", "#!/bin/sh\n"
                        + 'read local_ref local_sha remote_ref remote_sha\n'
                        + 'if [ "$local_sha" = 0000000000000000000000000000000000000000 ] '
                        + '&& [ "$remote_ref" = refs/heads/alpha-phase ]; then\n'
                        + f"git {destination}update-ref refs/heads/alpha-phase {later} {sha}\n"
                        + "fi\nexit 0\n")
                if outcome == "delete-failed":
                    self.executable(self.origin / "hooks/pre-receive", "#!/bin/sh\n"
                        + 'read old new ref\n'
                        + '[ "$new" != 0000000000000000000000000000000000000000 ]\n')
                if outcome != "no-promotion" and not direct_main:
                    _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {promote}\n")
                _ = self.git("config", "remote.origin.fetch",
                             "+refs/heads/alpha-branch:refs/remotes/origin/alpha-branch")
                if outcome != "no-promotion":
                    for branch in ("production", "main"):
                        _ = self.git("config", "--add", "remote.origin.fetch",
                                     f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
                with mock.patch("scripts.production.behavior_check.require_review") if direct_main else nullcontext():
                    result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                if direct_main:
                    self.assertIn("no promotion configured", result.process.stdout)
                    self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "main", cwd=self.origin), "")
                    main = self.git("rev-parse", "main", cwd=self.origin)
                    self.assertIn(f"send alpha: phase 2 merged and pushed as {main}; continue with the next step",
                                  result.process.stdout.splitlines())
                self.assertIn("ancestry: ok — checkpoint exists and is on origin/alpha-phase\n",
                              result.process.stdout)
                if outcome == "equal-patch":
                    self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "HEAD"), "")
                    self.assertNotIn(later, self.git("rev-list", "HEAD").splitlines())
                else:
                    self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=target), sha)
                    self.assertNotEqual(self.git("rev-parse", "HEAD^2", cwd=target), later)
                self.assertEqual((target / "outside.txt").exists(), outcome == "equal-patch")
                published_branch = "main" if direct_main else "production"
                self.assertEqual(self.git("rev-parse", published_branch, cwd=self.origin),
                                 self.git("rev-parse", "HEAD", cwd=target))
                remote = self.git("ls-remote", "--heads", "origin", "refs/heads/alpha-phase")
                local = self.git("for-each-ref", "--format=%(objectname)", "refs/heads/alpha-phase")
                if outcome == "suffix-only":
                    self.assertEqual(remote, f"{sha}\t{suffix_ref}")
                    self.assertEqual(local, sha)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch:")]
                    self.assertEqual(kept, ["branch: kept — alpha-phase: cannot read origin tip: "
                                            + "couldn't find remote ref refs/heads/alpha-phase"])
                elif outcome in ("ancestor", "direct-main", "explicit-phase", "local-only", "reused-name", "separate-rebase"):
                    self.assertEqual(remote, "")
                    self.assertEqual(local, "")
                    self.assertIn("branch: deleted — local alpha-phase", result.process.stdout)
                    if outcome != "local-only":
                        self.assertIn("branch: deleted — origin/alpha-phase", result.process.stdout)
                    if outcome == "separate-rebase":
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.root / "separate"), sha)
                    if outcome in ("ancestor", "reused-name"):
                        _ = self.git("update-ref", "refs/heads/archive", sha, cwd=self.origin)
                        _ = self.git("update-ref", "refs/heads/archive", sha)
                    if outcome in ("ancestor", "local-only"):
                        rerun = self.run_checkpoint(sha).process
                        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                        if outcome == "ancestor":
                            self.assertIn("is on origin/archive", rerun.stdout)
                            self.assertNotIn("branch: deleted", rerun.stdout)
                    if outcome == "reused-name":
                        replacement = self.git("rev-parse", f"{sha}^")
                        for source in ("local", "origin"):
                            with self.subTest(replacement=source):
                                local_tip = replacement if source == "local" else sha
                                origin_tip = replacement if source == "origin" else sha
                                _ = self.git("update-ref", "refs/heads/alpha-phase", local_tip)
                                _ = self.git("update-ref", "refs/heads/alpha-phase", origin_tip, cwd=self.origin)
                                rerun = self.run_checkpoint(sha).process
                                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                                kept = [line for line in rerun.stdout.splitlines() if line.startswith("branch:")]
                                self.assertEqual(kept, ["branch: kept — alpha-phase: "
                                                        + f"the submitted checkpoint is absent from the branch ({source})"])
                                self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase"), local_tip)
                                self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.origin),
                                                 origin_tip)
                    if outcome in ("ancestor", "explicit-phase", "reused-name"):
                        for folder in (self.checkout, self.origin):
                            self.assertEqual(self.git("rev-parse", "refs/heads/archive", cwd=folder), sha)
                elif outcome == "local-moved":
                    self.assertEqual(remote, "")
                    self.assertEqual(local, later)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch: kept")]
                    self.assertEqual(len(kept), 1)
                    self.assertIn("but expected", kept[0])
                else:
                    expected = later if outcome in ("direct-extra", "equal-patch", "moved", "unlanded") else sha
                    self.assertEqual(remote.split()[0], expected)
                    self.assertEqual(local, later if outcome in ("direct-extra", "live-owner", "local-unlanded") else sha)
                    if outcome == "equal-patch":
                        self.assertEqual(self.git("cherry", "origin/main", later).split()[0], "-")
                        self.record_cleanup_branch("archive")
                        rerun = self.run_checkpoint(sha)
                        self.assertEqual(rerun.process.returncode, 0, rerun.process.stdout + rerun.process.stderr)
                        self.assertIn("work has not reached main (origin)", rerun.process.stdout)
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase", cwd=self.origin), later)
                        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-phase"), sha)
                    reasons = {"live-owner": "uses this unit branch", "recorded-unit": "alpha uses this unit branch",
                               "staff-owner": "beta has a present worktree on this branch",
                               "linked-rebase": "a registered worktree holds this branch for a Git operation",
                               "linked-worktree": "uses this branch",
                               "merge-branch": "production merge branch",
                               "enrolled-merge-branch": "other uses this production merge branch",
                               "moved": "delete failed or branch moved", "unlanded": "work has not reached main (origin)",
                               "equal-patch": "work has not reached main (origin)",
                               "direct-extra": "work has not reached main (local, origin)",
                               "local-unlanded": "work has not reached main (local)",
                               "delete-failed": "delete failed", "no-promotion": "no promotion configured",
                               "unresolved production": "no checkout with an attached HEAD"}
                    self.assertIn(reasons[outcome], result.process.stdout)
                    kept = [line for line in result.process.stdout.splitlines() if line.startswith("branch: kept")]
                    self.assertEqual(len(kept), int(outcome != "no-promotion"))


if __name__ == "__main__":
    _ = unittest.main()
