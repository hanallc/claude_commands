"""Lint passes a clean commit only when the commit itself has no lint fault."""

from __future__ import annotations

from pathlib import Path
from typing import override
import unittest

from scripts.direct.verify_lint_cache_test_support import VerifyLintCacheFixture
from scripts.direct.verify_lint_free_mac_test_support import VerifyLintFreeMacFixture
from scripts.direct.verify_mac_offload_test_support import GIT_STUB
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

FAULT = "verify.sh: FAIL: the commit has a lint fault. Lint changed these files:\n  src/lib.rs\n"
IN_WORKTREE = FAULT + "verify.sh: the repaired files are in the worktree. Put them in a new commit.\n"


class VerifyLintCommitTests(VerifyLintCacheFixture):
    source: Path = Path()
    cache: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.use_real_toml_tools()
        self.source = self.root / "src/lib.rs"
        self.cache = self.enable_cache()
        # Mend repairs the source file in each run.
        self.environment["TEST_EDIT_DURING"] = "mend"

    def saved_results(self) -> list[str]:
        return [path.suffix for path in self.cache.glob("*") if path.suffix in (".pass", ".fail")]

    def assert_commit_fault(self, ending: str) -> None:
        before = self.source.read_text(encoding="utf-8")
        result = self.invoke_verify("lint", cwd=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stdout.endswith(ending), result.stdout + result.stderr)
        self.assertNotEqual(self.source.read_text(encoding="utf-8"), before)
        self.assertEqual(self.saved_results(), [])

    def test_a_repaired_commit_fails_until_its_repairs_are_committed(self) -> None:
        self.assert_commit_fault(IN_WORKTREE)
        self.run_git("restore", "--", "src/lib.rs")
        self.assert_commit_fault(IN_WORKTREE)

        self.run_git("-c", "user.name=Lint fixture", "-c", "user.email=lint@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "--quiet", "--all", "-m", "repairs")
        del self.environment["TEST_EDIT_DURING"]
        result = self.verify("lint")
        self.assertNotIn("(recorded)", result.stdout)
        self.assertEqual(self.saved_results(), [".pass"])

    def test_a_repaired_commit_in_a_numbered_copy_fails_and_names_the_files(self) -> None:
        self.environment["BUILDLOG_PREPARED_COPY"] = str(self.root)
        self.assert_commit_fault(
            FAULT + f"verify.sh: the repaired files are only in the numbered copy {self.root}, "
            + "and the next run in that copy removes them.\n"
            + "verify.sh: run lint in a worktree of this commit, then commit the repaired files.\n")

    def test_an_untracked_file_does_not_hide_the_fault_of_the_commit(self) -> None:
        _ = (self.root / ".unit.toml").write_text('plan = "standby"\n', encoding="utf-8")
        self.assert_commit_fault(IN_WORKTREE)

    def test_a_changed_tracked_file_passes_on_its_repairs(self) -> None:
        _ = self.source.write_text("pub fn draft() {}\n", encoding="utf-8")
        result = self.verify("lint")
        self.assertNotIn("lint fault", result.stdout + result.stderr)
        self.assertIn("// changed during mend\n", self.source.read_text(encoding="utf-8"))
        self.assertEqual(self.saved_results(), [".pass"])

    def test_a_repair_of_only_an_untracked_file_passes(self) -> None:
        del self.environment["TEST_EDIT_DURING"]
        # Git shows the new source file as untracked.
        _ = (self.root / ".git/info/exclude").write_text("/*\n!/src/\n", encoding="utf-8")
        draft = self.root / "src/draft.rs"
        _ = draft.write_text("fn draft() {}\n", encoding="utf-8")
        self.environment.update({
            "TEST_FIX_FILE": "src/draft.rs", "TEST_FIX_SOURCE": "pub fn draft() {}\n",
            "TEST_CLIPPY_STATUSES": "[101, 0]",
        })
        result = self.verify("lint")
        self.assertNotIn("lint fault", result.stdout + result.stderr)
        self.assertEqual(draft.read_text(encoding="utf-8"), "pub fn draft() {}\n")
        self.assertEqual(self.saved_results(), [".pass"])

    def test_a_commit_with_no_fault_passes(self) -> None:
        del self.environment["TEST_EDIT_DURING"]
        result = self.verify("lint")
        self.assertNotIn("lint fault", result.stdout + result.stderr)
        self.assertEqual(self.saved_results(), [".pass"])


class VerifyHeldLintCommitTests(VerifyLintFreeMacFixture):
    def test_a_commit_that_the_mac_repairs_fails(self) -> None:
        # Git reports a clean commit at the start and the file of the Mac at the end.
        self.write_executable(self.bin_directory / "git", GIT_STUB.replace("wanted=check-ignore", """
if [[ "$*" == *"--porcelain=v2 --branch"* ]]; then echo '# branch.oid abc1234'; exit 0; fi
if [[ "$*" == *"diff --name-only --no-renames --no-relative abc1234 --" ]]; then echo src/lib.rs; exit 0; fi
wanted=check-ignore"""))
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "applied")
        output, errors = self.queued_lint().communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertIn("the Mac fix pass passed; the worktree has its files", output + errors)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix"])
        self.assertTrue(output.endswith(IN_WORKTREE), output + errors)


if __name__ == "__main__":
    _ = unittest.main()
