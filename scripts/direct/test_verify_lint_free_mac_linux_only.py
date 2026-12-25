"""Test Mac lint with a Linux-only package."""
from __future__ import annotations

import unittest
from pathlib import Path

from scripts.lint.memory_test_support import write_config_fixture
from scripts.direct.verify_lint_free_mac_test_support import VerifyLintFreeMacFixture


class VerifyLintFreeMacTests(VerifyLintFreeMacFixture):
    def set_linux_only_sample(self) -> None:
        settings = Path(self.environment["MAC_TEST_CONFIG"])
        _ = write_config_fixture(settings, f"linux_only.{self.root.name}=sample\n", template="mac_test")
        git = self.bin_directory / "git"
        _ = git.write_text(git.read_text().replace(
            r"""    if has "$@"; then printf 'fixed-tree\n'; exit 0; fi""",
            r"""    if has "$@"; then
        wanted=--show-toplevel
        if has "$@"; then printf '%s\n' "$PACKAGE_ROOT"; fi
        printf 'fixed-tree\n'
        exit 0
    fi"""))

    def test_linux_only_workspace_lint_leaves_memory_for_the_mac(self) -> None:
        self.set_linux_only_sample()
        process = self.queued_lint()
        self.wait_until(lambda: self.mac_verbs() == ["mend-check"], "the Mac mend pass", (process,),
                        directory=self.runner_state)
        self.wait_for_memory_wait(process)
        self.assertEqual(self.local_mend(), [])
        self.release_memory()
        output = self.finish_lint(process)
        self.assertIn("another machine is free after", output)
        for step in ("mend", "clippy"):
            self.assertEqual(output.count(
                f"verify.sh: {step} passed on the Mac; natedev now runs it for the Linux-only code.\n"), 1, output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "clippy"])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fail-on-warn"]])
        self.assertEqual(sum(row["args"][:1] == ["clippy"] for row in self.cargo_events()), 1)

    def test_linux_only_mac_fix_judges_the_formatted_tree_on_both_machines(self) -> None:
        self.set_linux_only_sample()
        self.set_verb_answer("mend-check", "failed", 1)
        self.set_verb_answer("mend-fix", "passed", 0, "applied")
        runner = self.runner.read_text().replace(
            '    fix = fix_words[0] if fix_words else ""',
            '''    fix = fix_words[0] if fix_words else ""
    if verb_answer.name == "runner-answer-mend-check":
        verb_answer.unlink()''',
        )
        _ = self.runner.write_text(runner)
        process = self.queued_lint()
        self.wait_until(lambda: len(self.mac_verbs()) >= 2, "the Mac fix pass", (process,), directory=self.runner_state)
        self.wait_for_memory_wait(process)
        self.release_memory()
        output = self.finish_lint(process)
        self.assertIn("the Mac fix pass passed; the worktree has its files", output)
        self.assertEqual(self.mac_verbs(), ["mend-check", "mend-fix", "mend-check", "clippy"])
        self.assertEqual(self.local_mend(), [["mend", "--all-targets", "--workspace", "--fail-on-warn"]])
        self.assertEqual(sum(row["args"][:1] == ["clippy"] for row in self.cargo_events()), 1)


if __name__ == "__main__":
    _ = unittest.main()
