"""Lint passes a clean commit only when the commit itself has no lint fault."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import override
import unittest

from scripts.direct.verify_lint_cache_test_support import VerifyLintCacheFixture
from scripts.direct.verify_lint_free_mac_test_support import VerifyLintFreeMacFixture
from scripts.direct.verify_mac_offload_test_support import GIT_STUB, VERIFY
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

FAULT = "verify.sh: FAIL: the tested files have a lint fault. Lint changed these files:\n  src/lib.rs\n"
ALSO_FAILED = "verify.sh: lint also failed for another reason. Repair that error first.\n"
COMMIT_REPAIRS = "verify.sh: the repaired files are in the worktree. Commit them.\n"
IN_WORKTREE = FAULT + COMMIT_REPAIRS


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

    def add_to_cargo(self, source: str) -> None:
        """Run `source` in the Cargo stub before it reads its arguments."""
        cargo = self.root / "bin/cargo-stub"
        first = "arguments = sys.argv[1:]\n"
        _ = cargo.write_text(cargo.read_text(encoding="utf-8").replace(first, first + source, 1), encoding="utf-8")

    def assert_commit_fault(self, ending: str, *words: str, status: int = 1) -> None:
        before = self.source.read_text(encoding="utf-8")
        result = self.invoke_verify(*(words or ("lint",)), cwd=self.root)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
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
            + "verify.sh: run lint in the source worktree, then commit the repaired files.\n")

    def test_an_earlier_step_does_not_hide_the_fault_of_the_commit(self) -> None:
        self.add_to_cargo('''if arguments[:1] == ["check"]:
    with Path(os.environ["PACKAGE_ROOT"], "taplo.toml").open("a", encoding="utf-8") as settings:
        settings.write("# changed during check\\n")
    raise SystemExit(0)
''')
        self.assert_commit_fault(IN_WORKTREE, "check", "+", "lint")
        self.assertIn("# changed during check\n", (self.root / "taplo.toml").read_text(encoding="utf-8"))

    def leave_stopped_mac_fix(self) -> None:
        """Leave a Mac fix that stopped before it replaced the source file."""
        del self.environment["TEST_EDIT_DURING"]
        sibling = self.source.with_name(".lib.rs.mac-fix-test")
        _ = sibling.write_text("pub fn fixed() {}\n", encoding="utf-8")
        _ = (self.root / ".git/mac-fix.json").write_text(json.dumps({
            "state": "commit", "renames": [[f"src/{sibling.name}", "src/lib.rs"]], "removals": [],
            "digests": {"src/lib.rs": hashlib.sha256(self.source.read_bytes()).hexdigest()},
        }), encoding="utf-8")

    def test_the_files_of_a_stopped_mac_fix_fail_the_commit(self) -> None:
        self.add_to_cargo('if arguments[:1] == ["check"]:\n    raise SystemExit(0)\n')
        for words in (("lint",), ("check", "+", "lint")):
            with self.subTest(words=words):
                self.leave_stopped_mac_fix()
                self.assert_commit_fault(IN_WORKTREE, *words)
                self.assertEqual(self.source.read_text(encoding="utf-8"), "pub fn fixed() {}\n")
                self.assertFalse((self.root / ".git/mac-fix.json").exists())
                self.run_git("restore", "--", "src/lib.rs")
                self.environment["TEST_EDIT_DURING"] = "mend"

    def test_a_format_change_alone_fails_the_commit(self) -> None:
        del self.environment["TEST_EDIT_DURING"]
        # The Cargo stub formats the file only after a Clippy repair pass, and that pass changes no file.
        self.environment.update({"TEST_CLIPPY_STATUSES": "[101, 0]", "TEST_FMT_SOURCE": "pub fn formatted() {}\n"})
        self.assert_commit_fault(IN_WORKTREE)

    def test_a_second_error_comes_before_the_commit_of_the_repairs(self) -> None:
        self.environment["TEST_CLIPPY_STATUS"] = "101"
        self.assert_commit_fault(FAULT + ALSO_FAILED + COMMIT_REPAIRS, status=101)

    def test_a_signal_names_the_files_that_lint_changed(self) -> None:
        self.add_to_cargo('''if arguments[:1] == ["clippy"] and "--version" not in arguments:
    import signal
    signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))
    os.kill(int(os.environ["TEST_VERIFY_PID"]), signal.SIGTERM)
    signal.pause()
''')
        # The shell keeps its process id when it becomes verify.sh.
        result = subprocess.run(
            ["bash", "-c", 'export TEST_VERIFY_PID=$$; exec bash "$1" lint', "signal-lint", str(VERIFY)],
            cwd=self.root, env={**self.environment, "TEST_TAPLO_STATUS": "0",
                                "TEST_HANG_GUARD_SECS": str(TEST_HANG_GUARD_SECS)},
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        self.assertIn("verify.sh: lint did not finish. These files changed during lint:\n  src/lib.rs\n", result.stderr)
        self.assertEqual(self.saved_results(), [])

    def test_lint_does_not_start_when_git_cannot_read_the_state(self) -> None:
        git = self.root / "bin/git"
        self.write_executable(git, git.read_text(encoding="utf-8").replace(
            "import os, sys\n", 'import os, sys\nif "--porcelain=v2" in sys.argv:\n    raise SystemExit(128)\n', 1))
        before = self.source.read_text(encoding="utf-8")
        result = self.invoke_verify("lint", cwd=self.root)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Git cannot read the state of the worktree. This call stops before lint.", result.stderr)
        self.assertEqual(self.source.read_text(encoding="utf-8"), before)
        self.assertEqual(self.saved_results(), [])

    def test_an_untracked_file_does_not_hide_the_fault_of_the_commit(self) -> None:
        _ = (self.root / ".unit.toml").write_text('plan = "standby"\n', encoding="utf-8")
        self.assert_commit_fault(IN_WORKTREE)

    def test_a_changed_tracked_file_passes_on_its_repairs(self) -> None:
        _ = self.source.write_text("pub fn draft() {}\n", encoding="utf-8")
        # A start state from another call does not count.
        head = (self.root / ".git/refs/heads/main").read_text(encoding="utf-8").strip()
        self.environment["VERIFY_LINT_START"] = f"1:{head}"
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
if [[ "$*" == *"--no-relative abc1234 --" ]]; then printf 'src/lib.rs\\0'; exit 0; fi
wanted=check-ignore"""))
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "applied")
        process = self.queued_lint()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 1, output + errors)
        self.assertIn("the Mac fix pass passed; the worktree has its files", output + errors)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix"])
        self.assertTrue(output.endswith(IN_WORKTREE), output + errors)
        cache = self.board / "verify_cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual([*cache.glob("*.pass"), *cache.glob("*.fail")], [])


if __name__ == "__main__":
    _ = unittest.main()
