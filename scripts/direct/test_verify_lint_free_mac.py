"""Route a queued lint to the Mac before local repairs start."""
from __future__ import annotations

import unittest
from pathlib import Path

from scripts.direct.verify_lint_scope_test_support import write_fixture_cargo_mend
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct.verify_lint_free_mac_test_support import VerifyLintFreeMacFixture
from scripts.lint.memory_test_support import write_config_fixture


class VerifyLintFreeMacTests(VerifyLintFreeMacFixture):
    def test_clean_lint_leaves_memory_for_the_mac_without_local_repairs(self) -> None:
        process = self.queued_lint()
        output = self.finish_lint(process)
        self.assertIn("another machine is free after", output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "clippy"])
        self.assertEqual(self.local_mend(), [])
        local = [row["args"] for row in self.cargo_events()]
        self.assertTrue(any("fmt" in arguments and "--all" in arguments for arguments in local), local)
        self.assertFalse(any(arguments[:1] == ["clippy"] for arguments in local), local)
        self.assertEqual(list(Path(self.environment["TMPDIR"]).glob("tmp.*")), [])
        cache = self.board / "verify_cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(list(cache.glob("*.pass")), [])

    def test_a_lint_pass_with_clippy_on_the_mac_does_not_answer_a_natedev_lint(self) -> None:
        """The Mac compiles no Linux-only code, so its clippy pass cannot answer for natedev."""
        _ = write_config_fixture(self.root / "lint.conf", "mend=off\nfmt=on\nclippy=on\n")
        _ = self.finish_lint(self.queued_lint())
        self.assertEqual(self.mac_verbs(), ["clippy"])
        saved, = self.saved_results()
        self.assertIn("host=mac\n", saved.read_text())

        self.clear_observations()
        self.release_memory()
        again = self.verify("lint", "sample")
        self.assertIn("PASS (recorded)", again.stdout, again.stdout + again.stderr)

        local = self.verify("lint", "sample", "--local", "needs the Linux code")
        self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
        self.assertNotIn("PASS (recorded)", local.stdout)
        self.assertEqual(self.mac_verbs(), [])
        self.assertEqual(sum(row["args"][:1] == ["clippy"] and "--fix" not in row["args"]
                             for row in self.cargo_events()), 1)
        saved, = self.saved_results()
        self.assertNotIn("host=", saved.read_text())

    def test_mac_clippy_failure_after_remote_mend_is_not_cached(self) -> None:
        self.set_verb_answer("clippy", "failed", 1)
        process = self.queued_lint()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 1, output + errors)
        self.assertEqual(self.mac_verbs(), ["mend-check", "clippy"])
        self.assertEqual(self.local_mend(), [])
        cache = self.board / "verify_cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(list(cache.glob("*.fail")), [])

    def test_busy_mac_keeps_the_lint_in_the_local_memory_queue(self) -> None:
        self.environment["TEST_RUNNER_BUSY_UNTIL"] = str(self.runner_state / "mac-free")
        process = self.queued_lint()
        self.wait_for_memory_wait(process)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_mend(), [])
        self.release_memory()
        _ = self.finish_lint(process)
        self.assertEqual(self.mac_verbs(), [])
        self.assertEqual(sum(row["args"][:1] == ["clippy"] and "--fix" not in row["args"]
                             for row in self.cargo_events()), 1)
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fix", "--fail-on-warn"]])

    def test_mend_installed_during_the_memory_wait_prevents_cache_publication(self) -> None:
        self.environment["TEST_RUNNER_BUSY_UNTIL"] = str(self.runner_state / "mac-free")
        process = self.queued_lint()
        self.wait_for_memory_wait(process)
        write_fixture_cargo_mend(self.bin_directory / "cargo-mend", "replacement")
        self.release_memory()

        _ = self.finish_lint(process)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fix", "--fail-on-warn"]])
        cache = self.board / "verify_cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(list(cache.glob("*.pass")), [])


if __name__ == "__main__":
    _ = unittest.main()
