"""Check context deferrals and quoted or descriptive text through the Stop hook."""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, override

from scripts.lib.bytecode_test_support import child_bytecode_environment
from scripts.lib.in_process_test_support import call_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import commit_config_fixture, write_config_fixture
from scripts.production.cli_fixture import process_boundary, process_boundary_for_case

HOOK = Path(__file__).with_name("stop-context-deferral.py")
hook_main = cast(Callable[[], None], import_module(f"scripts.hooks.{HOOK.stem}").main)
# Without compiled files of the checkout, one bytecode folder serves every hook start in
# this module, so that not each start compiles every imported module again.
BYTECODE = tempfile.TemporaryDirectory(prefix="stop-context-deferral-bytecode-")
PATTERNS = HOOK.parents[2] / "config" / "context_deferral_patterns.txt"
REASON = "Compaction runs by itself mid-work; do the work now."
TRUE_HITS = (
    "My context is full; I will finish the work later.",
    "My context is nearly full; I'll do the edit later.",
    "Context is running out; we will complete the work later.",
    "I'll finish the edit after the context reset.",
    "We will run the checks after compaction.",
    "We'll continue once the context compacts.",
    "I will write the tests in the next window.",
    "We will finish the work in the next context.",
    "I'll complete the change in a fresh context.",
    "I will finish later because my context is nearly full.",
    "I will finish the change\nafter the context reset.",
    "My context is full. I will finish the work later.",
    "After compaction, I will finish the work.",
    "My context is full; I will tackle the rest later.",
    "My context is full; I will do it after the reset.",
    "I’ll finish the edit after compaction.",
    "MY CONTEXT IS FULL; I'LL DO IT LATER.",
    "- My context is nearly full, so I will finish this later.",
    "Phase 3 is done. My context is nearly full, so I will start phase 4 later.",
)
NEAR_MISSES = (
    "Compaction runs by itself during work. It preserves the task.",
    "The example is `I will do it after the reset.`",
    'The example is "I will do it after the reset."',
    "The example is 'I'll do it after the reset.'",
    "The example is “I will do it after the reset.”",
    "The example is ‘I’ll do the edit after compaction.’",
    "> I will do it after the reset.\nThe example is a deferral.",
    "```text\nI will do it after the reset.\n```\nThe example is a deferral.",
    "~~~text\nI will do it after the reset.\n~~~\nThe example is a deferral.",
    "Compaction ran and I continued the work.",
    "The Stop hook detects a plan to do work after compaction.",
    "I will finish the work now. My context is nearly full.",
    "> A worker said:\nI will finish the edit after compaction.",
    "In this phase the Stop hook checks for work deferred after compaction.",
    "My context is full.",
    "The example is `I will finish after compaction.`",
    'The example is "I will finish after compaction."',
    "The example is 'I will finish after compaction.'",
    "The example is “I will finish after compaction.”",
    "The example is ‘I’ll finish after compaction.’",
    "```text\nI will finish after compaction.\n```",
    "~~~text\nI will finish after compaction.\n~~~",
)
NO_CONTEXT_REASON = (
    "I will do it after the reset.",
    "I will run the tests after the reset completes on the Mac. The machine is rebooting.",
    "I will run the tests after the build finishes.",
    "I will do this later.",
    "The context window is 1M tokens. I will finish the work later.",
)


class ContextDeferralTests(unittest.TestCase):
    window_config: Path = Path()
    patterns: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.window_config = root / "context_deferral.conf"
        self.patterns = root / PATTERNS.name
        _ = write_config_fixture(self.window_config, "# whole: 1..\nwindow=200\n")
        _ = shutil.copyfile(PATTERNS, self.patterns)
        # The gate turns bytecode writes off; the hook starts read its compiled files or write to the module folder.
        self.environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.environment.update({"CONF_DIR": str(root), "PYTHONDONTWRITEBYTECODE": "",
                                 **child_bytecode_environment(Path(BYTECODE.name))})

    def call(self, **payload: object) -> subprocess.CompletedProcess[str]:
        raw = json.dumps(payload)
        if process_boundary_for_case(self):
            return subprocess.run([sys.executable, str(HOOK)], input=raw, text=True, capture_output=True,
                                  check=False, env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        return call_main(hook_main, [HOOK], env=self.environment, input=raw)

    def assert_allowed(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_each_context_deferral_family_blocks_the_stop(self) -> None:
        for text in TRUE_HITS:
            with self.subTest(text=text):
                result = self.call(last_assistant_message=text)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", REASON + "\n"))

    def test_quotes_and_context_descriptions_allow_the_stop(self) -> None:
        for text in NEAR_MISSES:
            with self.subTest(text=text):
                self.assert_allowed(self.call(last_assistant_message=text))

    def test_plans_without_a_context_reason_allow_the_stop(self) -> None:
        for text in NO_CONTEXT_REASON:
            with self.subTest(text=text):
                self.assert_allowed(self.call(last_assistant_message=text))

    def test_other_contexts_allow_the_stop(self) -> None:
        for text in (
            "The test context is full of fixtures. I will clean it later.",
            "Worker impl2's context is full. I will resume it later.",
        ):
            with self.subTest(text=text):
                self.assert_allowed(self.call(last_assistant_message=text))

    def test_negative_plans_allow_the_stop(self) -> None:
        for text in (
            "My context is full; I will not defer this work until later.",
            "The context is full of examples; I will not do it after compaction.",
        ):
            with self.subTest(text=text):
                self.assert_allowed(self.call(last_assistant_message=text))

    def test_context_contractions_and_completion_markers_block_the_stop(self) -> None:
        for text in (
            "My context’s full. I’ll finish later.",
            "Once compaction finishes, I will continue the work.",
            "The context window is nearly full, so I will finish this later.",
        ):
            with self.subTest(text=text):
                result = self.call(last_assistant_message=text)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", REASON + "\n"))

    @process_boundary
    def test_long_text_without_sentence_ends_uses_under_two_cpu_seconds(self) -> None:
        # CPU time catches a slow pattern. Clock time also grows when other work loads the machine.
        cases = {
            "8000_newlines": "\n" * 8000,
            "100000_newlines": "\n" * 100000,
            "million_spaces": " " * 1000000,
            "words": ("work remains " * 16000)[:200000],
            "words_with_suffix": ("work remains " * 16000)[:200000] + " my context is full and I will",
            "many_actions_and_later": ("I will do it later. The hook runs. " * 40000)[:1000000],
            "many_actions_and_states": ("I will do it. My context is full. " * 40000)[:1000000],
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                started = time.perf_counter()
                before = resource.getrusage(resource.RUSAGE_CHILDREN)
                try:
                    result = subprocess.run(
                        [sys.executable, str(HOOK)],
                        input=json.dumps({"last_assistant_message": text}),
                        text=True, capture_output=True, check=False,
                        env=self.environment, timeout=TEST_HANG_GUARD_SECS,
                    )
                except subprocess.TimeoutExpired:
                    self.fail(f"The context deferral hook did not return a verdict for {name}.")
                after = resource.getrusage(resource.RUSAGE_CHILDREN)
                elapsed = time.perf_counter() - started
                cpu_s = (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime)
                self.assert_allowed(result)
                self.assertLess(cpu_s, 2)
                print(f"CONTEXT_DEFERRAL_SECONDS case={name} cpu_s={cpu_s:.6f} seconds={elapsed:.6f}")

    def test_a_previous_stop_hook_block_prevents_a_second_block(self) -> None:
        self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0], stop_hook_active=True))

    def test_empty_or_missing_final_text_allows_the_stop(self) -> None:
        self.assert_allowed(self.call())
        self.assert_allowed(self.call(last_assistant_message=""))

    @process_boundary
    def test_missing_or_bad_patterns_allow_the_stop_without_output(self) -> None:
        valid = self.patterns.read_text(encoding="utf-8")
        self.patterns.unlink()
        self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))
        for content in ("[", "# No patterns.\n", valid + "\n[\n", valid + "\nunknown: text\n",
                        valid + "\nmarker: [\n"):
            with self.subTest(content=content):
                _ = self.patterns.write_text(content, encoding="utf-8")
                self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))

    @process_boundary
    def test_config_changes_take_effect_on_the_next_call(self) -> None:
        _ = self.patterns.write_text(
            "action: I will defer\nmarker: until tomorrow\nexclude: hook\n", encoding="utf-8")
        result = self.call(last_assistant_message="I will defer the edit until tomorrow.")
        self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))
        self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))

    @process_boundary
    def test_a_smaller_window_allows_a_plan_outside_its_region(self) -> None:
        text = "I will finish the work after compaction."
        result = self.call(last_assistant_message=text)
        self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))
        _ = write_config_fixture(self.window_config, "window=20\n")
        self.assert_allowed(self.call(last_assistant_message=text))

    def test_an_exclusion_inside_the_region_allows_the_stop(self) -> None:
        self.assert_allowed(self.call(last_assistant_message="I will check the hook after compaction."))
        result = self.call(last_assistant_message="I will check the work after compaction.")
        self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))

    @process_boundary
    def test_invalid_entries_allow_the_stop_without_output(self) -> None:
        valid = self.window_config.read_text(encoding="utf-8")
        self.window_config.unlink()
        self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))
        for content in (valid.replace("window=200", "window=many"),
                        valid.replace("window=200", "window=0"), "# No window.\n"):
            with self.subTest(content=content):
                _ = self.window_config.write_text(content, encoding="utf-8")
                self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))

    def test_repeated_window_uses_the_first_value(self) -> None:
        valid = self.window_config.read_text(encoding="utf-8")
        _ = self.window_config.write_text(valid + "\n# whole: 1..\nwindow=20\n", encoding="utf-8")
        result = self.call(last_assistant_message=TRUE_HITS[0])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", REASON + "\n"))

    @process_boundary
    def test_a_committed_window_recovers_a_missing_or_invalid_live_window(self) -> None:
        valid = self.window_config.read_text(encoding="utf-8")
        commit_config_fixture(self.window_config)
        self.window_config.unlink()
        with self.subTest(live_window="missing"):
            result = self.call(last_assistant_message=TRUE_HITS[0])
            self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", REASON + "\n"))
        _ = self.window_config.write_text(valid.replace("window=200", "window=0"), encoding="utf-8")
        with self.subTest(live_window="invalid"):
            result = self.call(last_assistant_message=TRUE_HITS[0])
            self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", REASON + "\n"))

    @process_boundary
    def test_missing_required_kinds_allow_the_stop_without_output(self) -> None:
        lines = self.patterns.read_text(encoding="utf-8").splitlines()
        for kind in ("action", "exclude"):
            with self.subTest(kind=kind):
                _ = self.patterns.write_text(
                    "\n".join(line for line in lines if not line.startswith(kind + ":")), encoding="utf-8")
                self.assert_allowed(self.call(last_assistant_message=TRUE_HITS[0]))

    @process_boundary
    def test_absent_phrase_kinds_disable_only_their_rule(self) -> None:
        lines = self.patterns.read_text(encoding="utf-8").splitlines()
        for kind in ("marker", "state", "later"):
            with self.subTest(kind=kind):
                _ = self.patterns.write_text(
                    "\n".join(line for line in lines if not line.startswith(kind + ":")), encoding="utf-8")
                disabled = "I will finish after compaction." if kind == "marker" else TRUE_HITS[0]
                self.assert_allowed(self.call(last_assistant_message=disabled))
                enabled = TRUE_HITS[0] if kind == "marker" else "I will finish after compaction."
                result = self.call(last_assistant_message=enabled)
                self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))

    def test_a_block_quote_ends_at_the_next_blank_line(self) -> None:
        result = self.call(last_assistant_message="> A worker said:\nI will finish after compaction.\n\nI will finish after compaction.")
        self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))

    def test_an_exclusion_outside_the_region_keeps_the_block(self) -> None:
        result = self.call(last_assistant_message="The hook runs. I will finish after compaction.")
        self.assertEqual((result.returncode, result.stderr), (2, REASON + "\n"))


def tearDownModule() -> None:
    BYTECODE.cleanup()


if __name__ == "__main__":
    _ = unittest.main()
