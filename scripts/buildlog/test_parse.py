#!/usr/bin/env python3
"""Tests for parse.py: what a step's argv names, and the facts its output shows.

The fixtures in testdata/ are real captured output (cargo clippy, doc, fmt,
mend, nextest --retries 2, lint sweep) from a two-crate scratch workspace;
the synthetic lines cover forms those runs never printed.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib.fixture_test_support import set_up_fixture
from scripts.build_hold import cargo_folder
from scripts.buildlog import index
from scripts.buildlog import parse
from scripts.buildlog import repository
from scripts.buildlog import test_record as record_tests
from scripts.buildlog.store import UNKNOWN_IDENTITY
from scripts.buildlog.test_index import use_test_log

from scripts.lib import test_hang_guard
from scripts.lint.memory_test_support import config_environment, write_config_fixture, write_config_fault

use_test_log()

TESTDATA = Path(__file__).with_name("testdata")
GIB = 1 << 30
MIB = 1 << 20

NEXTEST_TIMEOUT = """\
    Starting 3 tests across 1 binary
        SLOW [> 60.000s] (───) crate tests::sleepy
     TIMEOUT [ 120.002s] (1/3) crate tests::sleepy
        PASS [   0.010s] (2/3) crate tests::quick
        PASS [  61.500s] (3/3) crate tests::long
     Summary [ 121.000s] 3 tests run: 2 passed, 1 timed out, 0 skipped
"""

SWEEP_REMOVED = """\
lint sweep: /r/target is 99.5 GiB, over the 96.0 GiB budget
lint sweep: removed 158 orphaned files (1.5 GiB), copied-up output whose build unit is gone; left 98.0 GiB
lint sweep: removed 3 build units and 1 incremental dirs (2.0 GiB), last used 2026-09-01 10:00 to 2026-09-20 11:00; left 96.0 GiB
lint sweep: /r/target/doc index is 300.0 MiB, over the 250.0 MiB budget; removed /r/target/doc (100.0 MiB), rebuilt by the next doc run
"""


def fixture(name: str) -> str:
    return (TESTDATA / f"{name}.txt").read_text()


def facts(step: str, name: str) -> parse.LogFacts:
    return parse.log_facts(step, fixture(name))


def setUpModule() -> None:
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = cast(object, unittest.enterModuleContext(mock.patch.dict(os.environ, config_environment(root))))
    _ = write_config_fixture(root / "test_times.conf", "nextest_slow_test_s=1.0")


class ArgvTests(unittest.TestCase):
    def test_env_prefix_is_skipped(self) -> None:
        argv = [
            "env",
            "-u",
            "CARGO_MAKEFLAGS",
            "-u",
            "MAKEFLAGS",
            "-u",
            "MFLAGS",
            "RUSTDOCFLAGS=-D warnings",
            "cargo",
            "doc",
            "--no-deps",
            "--workspace",
        ]
        self.assertEqual(parse.step_name(argv), "doc")
        self.assertEqual(parse.step_name(["/usr/bin/env", "RUSTC_WRAPPER=", "cargo", "mend", "--fix"]), "mend")
        self.assertEqual(parse.step_name(["env", "FOO=1"]), "unknown")

    def test_toolchain_is_skipped(self) -> None:
        self.assertEqual(parse.step_name(["cargo", "+nightly", "fmt", "--all", "--check"]), "fmt")
        self.assertEqual(parse.toolchain(["cargo", "+nightly", "fmt", "--all", "--check"]), "+nightly")
        self.assertEqual(parse.toolchain(["env", "RUSTC_WRAPPER=", "cargo", "+stable", "mend"]), "+stable")
        self.assertIsNone(parse.toolchain(["cargo", "clippy", "--workspace"]))
        self.assertIsNone(parse.toolchain(["rustup", "+nightly"]))

    def test_global_options_before_the_subcommand_are_skipped(self) -> None:
        self.assertEqual(parse.step_name(["cargo", "-q", "nextest", "run"]), "nextest")
        self.assertEqual(parse.step_name(["cargo", "--color", "always", "clippy"]), "clippy")
        self.assertEqual(parse.step_name(["cargo", "+nightly", "--locked", "-Z", "x", "fmt"]), "fmt")
        self.assertEqual(parse.step_name(["cargo", "--config=term.color=never", "t"]), "t")
        self.assertEqual(parse.step_name(["cargo", "--version"]), "cargo")

    def test_sweep_and_other_programs(self) -> None:
        sweep = ["/home/u/.claude/scripts/lib/py", "/home/u/.claude/scripts/lint/sweep.py", "--dry-run"]
        self.assertEqual(parse.step_name(sweep), "sweep")
        self.assertEqual(parse.step_name(["cargo", "nextest", "run", "--workspace"]), "nextest")
        self.assertEqual(parse.step_name(["/nix/store/x/bin/cargo", "check"]), "check")
        self.assertEqual(parse.step_name(["cargo"]), "cargo")
        self.assertEqual(parse.step_name(["/usr/bin/taplo", "fmt"]), "taplo")
        self.assertEqual(parse.step_name([]), "unknown")

    def test_manifest_path(self) -> None:
        self.assertEqual(parse.manifest_path(["cargo", "clippy", "--manifest-path", "a/Cargo.toml"]), "a/Cargo.toml")
        self.assertEqual(parse.manifest_path(["cargo", "doc", "--manifest-path=b/Cargo.toml"]), "b/Cargo.toml")
        self.assertIsNone(parse.manifest_path(["cargo", "clippy", "--manifest-path"]))
        self.assertIsNone(parse.manifest_path(["cargo", "clippy"]))


class CleaningTests(unittest.TestCase):
    def test_carriage_return_keeps_the_last_redraw(self) -> None:
        self.assertEqual(parse.clean_lines("one\rtwo\r\nthree\r\n"), ["two", "three", ""])

    def test_ansi_and_redrawn_progress_bar(self) -> None:
        text = (
            "\x1b[1m\x1b[32m   Compiling\x1b[0m alpha v0.1.0 (/r/alpha)\n"
            + "\x1b[1m\x1b[36m    Building\x1b[0m [=====>   ] 3/5: beta\r\x1b[K"
            + "\x1b[1m\x1b[32m    Finished\x1b[0m `dev` profile [unoptimized] target(s) in 1m 05s\n"
            + "\x1b]8;;https://example.com\x07link\x1b]8;;\x07\n"
        )
        lines = parse.clean_lines(text)
        self.assertEqual(lines[0], "   Compiling alpha v0.1.0 (/r/alpha)")
        self.assertEqual(lines[2], "link")
        result = parse.log_facts("check", text)
        self.assertEqual(result["finished_s"], 65.0)
        self.assertEqual(result["crates_compiled"], 1)


class FixtureTests(unittest.TestCase):
    def test_compiled_names_keep_every_counted_line_in_log_order(self) -> None:
        text = (
            "\x1b[32m   Compiling hana v0.1.0 (/r/hana)\x1b[0m\n"
            + "    Checking dependency-one v2.3.4\n"
            + "   Compiling hana v0.1.0 (/r/hana)\n"
            + " Documenting docs_lib v0.5.0\n"
            + "warning: Compiling not_a_crate v1.0.0\n"
            + "    Building [====>] 4/5: progress_only\n"
            + "   Compiling without_a_version\n"
        )
        result = parse.log_facts("nextest", text)
        self.assertEqual(result["compiled_crate_names"], ["hana", "dependency-one", "hana", "docs_lib"])
        self.assertEqual(result["crates_compiled"], 4)

    def test_captured_fixture_names_match_counts_including_documentation_duplicates(self) -> None:
        for name, expected in (
            ("clippy", ["alpha", "beta"]),
            ("doc", ["alpha", "alpha", "beta"]),
            ("nextest", ["alpha", "beta"]),
            ("mend", ["alpha", "beta"]),
            ("fmt", []),
        ):
            with self.subTest(fixture=name):
                result = facts(name, name)
                self.assertEqual(result["compiled_crate_names"], expected)
                self.assertEqual(result["crates_compiled"], len(expected))

    def test_unobserved_compilation_is_unknown_but_a_captured_empty_log_is_zero(self) -> None:
        unobserved = parse.no_facts()
        self.assertIsNone(unobserved["crates_compiled"])
        self.assertIsNone(unobserved["compiled_crate_names"])
        observed = parse.log_facts("nextest", "")
        self.assertEqual(observed["crates_compiled"], 0)
        self.assertEqual(observed["compiled_crate_names"], [])

    def test_clippy_error_before_finished(self) -> None:
        result = facts("clippy", "clippy")
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["warnings"], 0)
        self.assertEqual(result["crates_compiled"], 2)
        self.assertIsNone(result["finished_s"])
        self.assertIsNone(result["tests"])
        self.assertIsNone(result["mend_fixes"])

    def test_gate_counts_indented_diagnostics(self) -> None:
        text = (
            "--- fixture/test_module.py exit=1 ---\n"
            "  error[E0308]: mismatched types\n"
            "    --> src/lib.rs:4:8\n"
            "    error: text already indented in the module\n"
            "  warning: unused variable\n"
            "    --> src/lib.rs:6:5\n"
            "--- end module failure ---\n"
            "warning: unused variable\n"
            "  --> src/lib.rs:6:5\n"
        )
        result = parse.log_facts("gate.py", text)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["warnings"], 1)
        self.assertIsNone(result["sweep_freed_bytes"])

    def test_nextest_leaves_indented_test_output_out_of_diagnostics(self) -> None:
        text = (
            "warning: unused variable\n"
            "        FAIL [   0.003s] (1/1) alpha tests::fails\n"
            "  stderr ───\n"
            "  error: text from the test\n"
            "  warning: more text from the test\n"
            "     Summary [   0.003s] 1 test run: 0 passed, 1 failed, 0 skipped\n"
        )
        result = parse.log_facts("nextest", text)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["warnings"], 1)
        self.assertEqual(result["tests_failed"], 1)

    def test_doc(self) -> None:
        result = facts("doc", "doc")
        self.assertEqual(result["finished_s"], 0.39)
        self.assertEqual(result["crates_compiled"], 3)
        self.assertEqual(result["errors"], 0)

    def test_fmt_prints_nothing_to_count(self) -> None:
        result = facts("fmt", "fmt")
        self.assertIsNone(result["finished_s"])
        self.assertEqual(result["crates_compiled"], 0)
        self.assertEqual(result["warnings"], 0)
        self.assertIsNone(result["tests_run"])

    def test_nextest_counts_and_rows(self) -> None:
        result = facts("nextest", "nextest")
        self.assertEqual(result["finished_s"], 3.16)
        self.assertEqual(result["tests_run"], 5)
        self.assertEqual(result["tests_passed"], 4)
        self.assertEqual(result["tests_failed"], 1)
        self.assertEqual(result["tests_skipped"], 0)
        self.assertEqual(result["tests_flaky"], 1)
        self.assertEqual(result["tests_retried"], 2)
        self.assertEqual(result.get("observed_tests"), {
            "by_binary": {
                "alpha": ["tests::fails", "tests::adds", "tests::flaky", "tests::slow"],
                "beta": ["tests::doubles"],
            },
            "complete": True,
        })
        # The warning cargo repeats for the lib test target counts once.
        self.assertEqual(result["warnings"], 1)
        rows = {row["test"]: row for row in result["tests"] or []}
        self.assertEqual(set(rows), {"tests::fails", "tests::flaky", "tests::slow"})
        self.assertEqual((rows["tests::fails"]["status"], rows["tests::fails"]["attempts"]), ("failed", 3))
        self.assertEqual((rows["tests::flaky"]["status"], rows["tests::flaky"]["attempts"]), ("flaky", 2))
        self.assertEqual(rows["tests::slow"]["status"], "passed")
        self.assertEqual(rows["tests::slow"]["duration_s"], 1.505)
        self.assertEqual(rows["tests::slow"]["binary"], "alpha")

    def test_nextest_lines_after_summary_are_ignored(self) -> None:
        late = "  TRY 3 FAIL [   9.000s] (───) alpha tests::late\n        PASS [   5.000s] (6/6) beta tests::after\n"
        result = parse.log_facts("nextest", fixture("nextest") + late)
        tests = {row["test"] for row in result["tests"] or []}
        self.assertEqual(tests, {"tests::fails", "tests::flaky", "tests::slow"})
        self.assertEqual(result["tests_run"], 5)
        self.assertEqual(result.get("observed_tests"), facts("nextest", "nextest").get("observed_tests"))

    def test_mend_times_and_fixes(self) -> None:
        result = facts("mend", "mend")
        self.assertEqual(result["mend_check_s"], 0.13)
        self.assertEqual(result["mend_s"], 0.0)
        self.assertEqual(result["finished_s"], 0.13)
        self.assertEqual(result["warnings"], 2)
        self.assertIsNone(result["mend_fixes"])
        self.assertEqual(facts("mend", "mendfix")["mend_fixes"], 1)
        self.assertEqual(facts("mend", "mendfix2")["mend_fixes"], 0)
        self.assertIsNone(facts("mend", "mendfail")["mend_fixes"])
        # The same warning printed three times is one diagnostic.
        self.assertEqual(facts("mend", "mendfix")["warnings"], 1)

    def test_mend_minutes(self) -> None:
        result = parse.log_facts("mend", "    Finished in 1m 05.5s (check: 1m 02.0s, mend: 3.5s)\n")
        self.assertEqual(result["mend_check_s"], 62.0)
        self.assertEqual(result["mend_s"], 3.5)
        self.assertEqual(result["finished_s"], 62.0)


class StepBuildIdentityRecordingTests(unittest.TestCase):
    fixture: record_tests.RecordTests  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.fixture = set_up_fixture(self.addCleanup, record_tests.RecordTests())
        self.enterContext(mock.patch.dict(os.environ))
        if "CARGO_TARGET_DIR" in os.environ:
            del os.environ["CARGO_TARGET_DIR"]

    def test_target_dir_is_resolved_from_step_cwd_and_the_workspace_default(self) -> None:
        _ = (self.fixture.repo / "Cargo.toml").write_text("[workspace]\n")
        absolute = str(self.fixture.base / "shared-target")
        cases: tuple[tuple[dict[str, str], str], ...] = (
            ({"CARGO_TARGET_DIR": "../shared-target"}, absolute),
            ({"CARGO_TARGET_DIR": absolute}, absolute),
            ({"CARGO_TARGET_DIR": ""}, str(self.fixture.repo / "target")),
            ({}, str(self.fixture.repo / "target")),
        )
        for environment, expected in cases:
            with self.subTest(environment=environment):
                folder = self.fixture.folder_context(record_tests.NEXTEST, extra=environment)
                row = self.fixture.step(0, "0", "", "", record_tests.NEXTEST,
                                        {**environment, "BUILDLOG_TARGET_FOLDER": folder})
                self.assertEqual(row["cwd"], str(self.fixture.repo))
                self.assertEqual(row["target_dir"], expected)

    def test_repository_identity_uses_origin_or_the_root_commit(self) -> None:
        root_commit = self.fixture.git("rev-list", "--max-parents=0", "HEAD", cwd=self.fixture.repo)
        self.assertEqual(repository.repository_key(str(self.fixture.repo)), "git-root:" + root_commit)
        row = self.fixture.step(0, "0", "", "", record_tests.NEXTEST)
        self.assertEqual(row["repo_identity"], "git-root:" + root_commit)
        self.assertEqual(self.fixture.git("remote", "add", "origin", "git@GitHub.com:example/hana.git", cwd=self.fixture.repo), "")
        self.assertEqual(repository.repository_key(str(self.fixture.repo)), "https://github.com/example/hana")
        row = self.fixture.step(0, "0", "", "", record_tests.NEXTEST)
        self.assertEqual(row["repo_identity"], "https://github.com/example/hana")

    def test_step_outside_a_repository_records_unknown_identity(self) -> None:
        directory = self.fixture.base / "not-a-repository"
        directory.mkdir()
        self.assertEqual(repository.repository_key(str(directory)), UNKNOWN_IDENTITY)
        result = self.fixture.record(
            "step", "0", str(record_tests.START), str(record_tests.START + 12.5),
            "0", "", "", *record_tests.NEXTEST, cwd=directory,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.fixture.records()[-1]
        self.assertEqual(row["cwd"], str(directory))
        self.assertEqual(row["repo_identity"], UNKNOWN_IDENTITY)
        self.assertEqual(row["target_dir"], "unresolved")
        self.assertEqual(index.update(), 1)
        with closing(index.read_only()) as connection:
            indexed = cast(list[tuple[str, str, str | None]], connection.execute(
                "SELECT target_dir, repo_identity, target_folder FROM steps").fetchall())
        self.assertEqual(indexed, [("unresolved", UNKNOWN_IDENTITY, None)])

    def test_scoped_step_keeps_the_recorder_repository_instead_of_phase_context(self) -> None:
        self.assertEqual(self.fixture.git("remote", "add", "origin", "https://example.com/actual/hana.git", cwd=self.fixture.repo), "")
        phase = self.fixture.base / "test-phase.json"
        with phase.open("w") as output:
            json.dump({
                "repo_identity": "phase-context-repository", "test_scope": "filtered",
                "package": "hana", "filters": ["one"], "test_threads": 8,
                "call_id": "phase-call", "test_phase_peak_bytes": 1700, "test_phase_started_at": 1001,
            }, output)
        row = self.fixture.step(0, "0", "", "", record_tests.NEXTEST, {"BUILDLOG_TEST_PHASE_FILE": str(phase)})
        self.assertEqual(row["repo_identity"], "https://example.com/actual/hana")
        self.assertEqual(row["test_scope"], "filtered")
        self.assertEqual(row["filters"], ["one"])
        self.assertEqual(row["test_phase_peak_bytes"], 1700)

    def test_step_loads_one_configuration_module_in_script_and_package_forms(self) -> None:
        source = """\
import json
from pathlib import Path
import os
import runpy
import sys

mode, script, checkout, arguments = sys.argv[1:]
path = Path(script)
arguments = json.loads(arguments)
if mode == "script":
    os.chdir(checkout)
    sys.argv = [script, *arguments]
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as result:
        assert result.code == 0, result.code
else:
    from scripts.buildlog import record
    os.chdir(checkout)
    assert record.main(arguments) == 0
conf_path = path.parents[1] / "lib/conf.py"
modules = {name: module for name, module in sys.modules.copy().items()
           if getattr(module, "__file__", None)
           and Path(module.__file__).resolve() == conf_path}
assert len({id(module) for module in modules.values()}) == 1, list(modules)
"""
        for mode in ("script", "package"):
            with self.subTest(mode=mode):
                handoff = self.fixture.handoff().rename(self.fixture.base / f"handoff-{mode}.log")
                arguments = ["step", "0", str(record_tests.START), str(record_tests.START + 1),
                             "0", str(handoff), "", *record_tests.NEXTEST]
                result = subprocess.run(
                    [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", source, mode, str(record_tests.SCRIPT), str(self.fixture.repo), json.dumps(arguments)],
                    cwd=Path(__file__).resolve().parents[2], env=self.fixture.environment(), capture_output=True, text=True,
                    timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.fixture.records()[-1]["step"], "nextest")

    def test_step_rows_keep_compiled_names_and_tty_rows_keep_them_unknown(self) -> None:
        for tty, expected in (("0", ["alpha", "beta"]), ("1", None)):
            with self.subTest(tty=tty):
                row = self.fixture.step(0, tty, str(self.fixture.handoff()), "", record_tests.NEXTEST)
                self.assertEqual(row["compiled_crate_names"], expected)
                self.assertEqual(row["crates_compiled"], len(expected) if expected is not None else None)


class SweepTests(unittest.TestCase):
    def test_within_budget_dry_run_frees_nothing(self) -> None:
        self.assertEqual(facts("sweep", "sweep")["sweep_freed_bytes"], 0)

    def test_removed_orphans_units_and_doc(self) -> None:
        result = parse.log_facts("sweep", SWEEP_REMOVED)
        self.assertEqual(result["sweep_freed_bytes"], 3 * GIB + GIB // 2 + 100 * MIB)

    def test_would_remove_frees_nothing(self) -> None:
        result = parse.log_facts("sweep", SWEEP_REMOVED.replace("removed", "would remove"))
        self.assertEqual(result["sweep_freed_bytes"], 0)

    def test_only_a_sweep_step_counts(self) -> None:
        self.assertIsNone(parse.log_facts("clippy", SWEEP_REMOVED)["sweep_freed_bytes"])


class NextestFormTests(unittest.TestCase):
    def test_stress_failed(self) -> None:
        passed = "     Summary [ 159.173s] 20/20 stress run iterations: 20 passed"
        failed = "     Summary [ 159.173s] 20/20 stress run iterations: 17 passed, 3 failed"
        for text, expected in (
            (passed, False),
            (failed, True),
            (failed.replace("3 failed", "\x1b[31m3\x1b[0m failed"), True),
            (failed + "\n" + passed, True),
            ("Summary [  10.012s] 4 stress run iterations: 3 passed, 1 failed", True),
            ("Summary [   0.001s] 1 stress run iteration: 0 passed", True),
            ("Summary [   2.001s] 3/20 stress run iterations: 2 passed; cancelled due to test failure", True),
            ("Summary [   1.002s] 4 tests run: 3 passed, 1 failed", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse.stress_failed(text), expected)

    def test_logs_without_test_results_do_not_require_the_nextest_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary)
            _ = write_config_fixture(config / "test_times.conf")
            _ = write_config_fault(config / "test_times.conf", "nextest_slow_test_s=unusable")
            with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
                result = parse.test_results(["    Checking hana v0.1.0", "    Finished in 0.10s"])
                self.assertEqual((result.timing_rows, result.summaries), ([], []))
                self.assertEqual(result.observed, {"by_binary": {}, "complete": False})
                with self.assertRaises(ValueError):
                    _ = parse.test_results(["        PASS [ 2.000s] hana tests::slow"])

    def test_slow_and_timeout(self) -> None:
        result = parse.log_facts("nextest", NEXTEST_TIMEOUT)
        self.assertEqual(result["tests_run"], 3)
        self.assertEqual(result["tests_passed"], 2)
        self.assertEqual(result["tests_failed"], 1)
        rows = {row["test"]: row for row in result["tests"] or []}
        self.assertEqual(set(rows), {"tests::sleepy", "tests::long"})
        sleepy = rows["tests::sleepy"]
        self.assertEqual((sleepy["status"], sleepy["slow"], sleepy["attempts"]), ("timed_out", True, 1))
        self.assertEqual(sleepy["duration_s"], 120.002)
        self.assertEqual((rows["tests::long"]["status"], rows["tests::long"]["slow"]), ("passed", False))

    def test_partial_run_summary(self) -> None:
        text = "     Summary [   0.500s] 2/5 tests run: 1 passed, 1 failed, 3 skipped\n"
        result = parse.log_facts("nextest", text)
        self.assertEqual(
            (result["tests_run"], result["tests_passed"], result["tests_failed"], result["tests_skipped"]),
            (2, 1, 1, 3),
        )

    def test_singular_and_exec_failed(self) -> None:
        text = "     Summary [   0.100s] 1 test run: 0 passed, 1 exec failed, 0 skipped\n"
        result = parse.log_facts("nextest", text)
        self.assertEqual((result["tests_run"], result["tests_failed"]), (1, 1))

    def test_nextest_without_summary_still_lists_rows(self) -> None:
        result = parse.log_facts("nextest", "  TRY 1 FAIL [   0.003s] (───) alpha tests::fails\n")
        self.assertIsNone(result["tests_run"])
        self.assertEqual([row["test"] for row in result["tests"] or []], ["tests::fails"])
        self.assertEqual(result.get("observed_tests"), {"by_binary": {"alpha": ["tests::fails"]}, "complete": False})


class CargoSubcommandTests(unittest.TestCase):
    def test_build_verbs_match_the_wrapper_and_lookup_verbs_pass(self) -> None:
        self.assertEqual(parse.CARGO_BUILD_VERBS, cargo_folder.wrapper_words("build_subcommands"))
        for verb in parse.CARGO_BUILD_VERBS | {"metadata", "locate-project", "tree", "version", "search"}:
            with self.subTest(verb=verb):
                self.assertEqual(parse.cargo_subcommand(("+nightly", "--config=term.color=never", verb)), verb)
        self.assertEqual(parse.cargo_subcommand(("+stable", "-v")), "")

    def test_option_values_cannot_turn_a_lookup_into_a_build(self) -> None:
        for option in parse.CARGO_VALUE_OPTIONS:
            with self.subTest(option=option):
                self.assertEqual(parse.cargo_subcommand((option, "build", "metadata")), "metadata")
                self.assertEqual(parse.cargo_subcommand((option, "metadata", "check")), "check")
        self.assertEqual(parse.cargo_subcommand(("--config",)), "")

    def test_cargo_front_call_splits_front_options_from_cargo_words(self) -> None:
        for words, call in (
                (("--front", "/f/cargo", "--shared-folder", "/run/x", "--cargo", "/c", "--", "build"),
                 parse.CargoFrontCall("/f/cargo", "/run/x", "/c", ("build",))),
                (("--front", "/f/cargo", "--", "--front", "test"), parse.CargoFrontCall("/f/cargo", "", "", ("--front", "test"))),
                (("check",), parse.CargoFrontCall("", "", "", ("check",)))):
            with self.subTest(words=words):
                self.assertEqual(parse.cargo_front_call(words), call)


if __name__ == "__main__":
    _ = unittest.main()
