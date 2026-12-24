"""Test local and remote repairs after the Mac reports lint findings."""
from __future__ import annotations

import hashlib
import json
import subprocess
import unittest

from scripts.direct.verify_mac_offload_test_support import GIT_STUB, VERIFY
from scripts.lib.shell_test_support import shell_functions
from scripts.direct.verify_lint_scope_test_support import CARGO_STUB
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct.verify_lint_free_mac_test_support import VerifyLintFreeMacFixture


class VerifyLintFreeMacTests(VerifyLintFreeMacFixture):
    def stopped_mac_return(self, record: str) -> subprocess.CompletedProcess[str]:
        _ = (self.root / ".git/mac-fix.json").write_text(record)
        self.write_executable(self.bin_directory / "git", GIT_STUB.replace(
            "wanted=check-ignore", """
if [[ "$*" == *"--git-path "* ]]; then echo "$PACKAGE_ROOT/.git/${!#}"; exit 0; fi
wanted=check-ignore"""))
        return self.call_mac_functions(shell_functions(VERIFY, "finish_mac_fix", "run_mac_lint_fix") + """
LINT_HELD_FORCE_MAC=0
FEATURE_FLAGS=()
invoke_mend() { MAC_FIX_RESULT=failed; STEP_RAN_ON_MAC=1; }
run_held_lint_clippy() { cat src/lib.rs > repair-input; }
run_mac_lint_fix
""")

    def test_mac_return_finishes_before_local_repair(self) -> None:
        source = self.root / "src/lib.rs"
        sibling = self.root / "src/.lib.rs.mac-fix-test"
        _ = sibling.write_text("pub fn fixed() {}\n")
        result = self.stopped_mac_return(json.dumps({
            "state": "commit", "renames": [["src/" + sibling.name, "src/lib.rs"]], "removals": [],
            "digests": {"src/lib.rs": hashlib.sha256(source.read_bytes()).hexdigest()},
        }))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "repair-input").read_text(), "pub fn fixed() {}\n")
        self.assertFalse(sibling.exists())
        self.assertFalse((self.root / ".git/mac-fix.json").exists())
        self.assertIn("finished a stopped Mac fix", result.stdout)

    def test_unreadable_mac_record_stops_before_local_repair(self) -> None:
        result = self.stopped_mac_return("{")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the stopped Mac fix could not be finished", result.stderr)
        self.assertFalse((self.root / "repair-input").exists())
        self.assertEqual((self.root / ".git/mac-fix.json").read_text(), "{")

    def test_mac_finding_returns_to_memory_and_repairs_on_natedev(self) -> None:
        self.environment.update({"TEST_RUNNER_MAC": "failed", "TEST_RUNNER_STATUS": "101"})
        process = self.queued_lint()
        self.wait_until(lambda: len(self.runner_events()) == 3, "the Mac judgments and fix pass", (process,),
                        directory=self.runner_state)
        self.wait_for_memory_wait(process)
        self.assertEqual(self.local_mend(), [])
        self.set_mac_answer("passed", "", 0)
        self.release_memory()
        output = self.finish_lint(process)
        self.assertIn("the Mac fix pass did not finish; natedev repairs the tree", output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix", "clippy", "clippy"])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fix", "--fail-on-warn"]])
        local = [row["args"] for row in self.cargo_events()]
        self.assertFalse(any(arguments[:1] == ["clippy"] for arguments in local), local)

    def test_mac_fix_pass_repairs_the_copy_without_natedev(self) -> None:
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "applied")
        process = self.queued_lint()
        output = self.finish_lint(process)
        self.assertIn("the Mac fix pass passed; the worktree has its files", output)
        # mend-fix runs clippy on the fixed copy, so no held clippy follows it.
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix"])
        fix_words = self.runner_events()[1]["args"]
        self.assertIn("--workspace", fix_words)
        self.assertNotIn("--fail-on-warn", fix_words)
        self.assertEqual(self.local_mend(), [])
        local = [row["args"] for row in self.cargo_events()]
        self.assertFalse(any(arguments[:1] == ["clippy"] for arguments in local), local)

    def test_refused_mac_fix_repairs_on_natedev(self) -> None:
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "refused")
        process = self.queued_lint()
        self.wait_until(lambda: len(self.runner_events()) == 3, "the Mac judgments and fix pass", (process,),
                        directory=self.runner_state)
        self.wait_for_memory_wait(process)
        self.assertEqual(self.local_mend(), [])
        self.release_memory()
        output = self.finish_lint(process)
        self.assertIn("the Mac fix pass did not finish; natedev repairs the tree", output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix", "clippy", "clippy"])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fix", "--fail-on-warn"]])

    def test_refused_mac_fix_does_not_cache_failed_lint(self) -> None:
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "refused")
        # Make the local repair fail before it changes the tree.
        self.write_executable(self.bin_directory / "cargo", CARGO_STUB + '''
if arguments[:1] == ["mend"]:
    raise SystemExit(1)
''')
        process = self.queued_lint()
        self.wait_until(lambda: len(self.runner_events()) == 3, "the Mac judgments and fix pass", (process,),
                        directory=self.runner_state)
        self.wait_for_memory_wait(process)
        self.release_memory()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(process.returncode, 1, output + errors)
        self.assertIn("the Mac fix pass did not finish", output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix", "clippy"])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fix", "--fail-on-warn"]])
        cache = self.board / "verify_cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(list(cache.glob("*.fail")), [])


if __name__ == "__main__":
    _ = unittest.main()
