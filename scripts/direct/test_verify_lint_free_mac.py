"""Route a queued lint to the Mac before local repairs start."""
from __future__ import annotations

import unittest
from pathlib import Path
from typing import override

from scripts.lib.process_supervisor import ManagedProcess
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_queue import admission_protocol as wire, placement
from scripts.direct.verify_hold_wait_test_support import VerifyHoldTools
from scripts.direct.verify_lint_scope_test_support import CARGO_STUB, SCRIPTS, TAPLO_STUB, write_fixture_cargo_mend
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class VerifyLintFreeMacTests(VerifyHoldTools):
    @override
    def setUp(self) -> None:
        super().setUp()
        caller_admission(self, self.root, self.environment).configure(waiting_pass_seconds=0.25)
        self.write_executable(self.bin_directory / "cargo", CARGO_STUB)
        write_fixture_cargo_mend(self.bin_directory / "cargo-mend")
        self.write_executable(self.bin_directory / "taplo", TAPLO_STUB)
        config = self.root / "lint.conf"
        _ = write_config_fixture(config, "mend=on\nfmt=on\nclippy=on\n")
        self.environment.update({
            "LINT_CONFIG_READER": str(SCRIPTS / "lint/lint_config.sh"),
            "CONF_DIR": str(config.parent),
            "LINT_SKIP_SWEEP": "1",
            "TEST_TAPLO_EVENTS": str(self.root / "taplo-events.jsonl"),
            "TEST_TAPLO_STATUS": "0",
            "TEST_RUNNER_MAC": "passed",
            "TEST_RUNNER_STATUS": "0",
        })

    def queued_lint(self) -> ManagedProcess[str]:
        _ = self.hold_memory()
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        controls.set_host("mac", placement.TemporaryExclusion("busy"))
        previous = admission.server.reply_filter

        def release_provider(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.Wait):
                _ = controls.hosts.pop("mac", None)
            return previous(reply)

        admission.server.reply_filter = release_provider
        process = self.start_verify("lint", "sample")
        self.addCleanup(self.stop_verify, process)
        return process

    def finish_lint(self, process: ManagedProcess[str]) -> str:
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        return output + errors

    def release_memory(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            admission.free(64 * 1024**3)

    def local_mend(self) -> list[list[str]]:
        return [row["args"] for row in self.cargo_events() if row["args"][:1] == ["mend"]]

    def mac_verbs(self) -> list[str]:
        words = [row["args"] for row in self.runner_events()]
        for arguments in words:
            self.assertNotIn("--fix", arguments)
        return [arguments[arguments.index("--verb") + 1] for arguments in words]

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
