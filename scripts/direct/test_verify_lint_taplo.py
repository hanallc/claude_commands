"""Check workspace TOML formatting and cached formatting failures."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest
from typing import override
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct import verify_lint_scope_test_support as support
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyLintScopeTests(support.VerifyLintScopeFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = caller_admission(self, self.root, self.environment)

    def test_check_rejects_malformed_tracked_toml_with_literal_brackets(self) -> None:
        tracked, untracked = self.toml_glob_neighbors(untracked_text="value = 2\n")
        before = untracked.read_bytes(), untracked.stat().st_mtime_ns
        result = self.invoke_workspace_taplo("--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"verify.sh: {tracked.name}: TOML is invalid or not properly formatted.", result.stderr)
        self.assertEqual((untracked.read_bytes(), untracked.stat().st_mtime_ns), before)
        _ = tracked.write_text("value = 1\n", encoding="utf-8")
        result = self.invoke_workspace_taplo("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_silent_taplo_check_failure_has_a_diagnostic(self) -> None:
        self.write_shell(self.root / "bin/taplo", "exit 1\n")
        result = self.invoke_workspace_taplo("--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            "verify.sh: Cargo.toml: TOML is invalid or not properly formatted.",
            "verify.sh: taplo.toml: TOML is invalid or not properly formatted.",
            "verify.sh: TOML check failed; files can be invalid or not properly formatted.",
        ])

    def test_fix_formats_tracked_toml_with_literal_brackets_and_preserves_untracked_neighbor(self) -> None:
        tracked, untracked = self.toml_glob_neighbors(untracked_text="value=2\n")
        before = untracked.read_bytes(), untracked.stat().st_mtime_ns
        result = self.invoke_workspace_taplo()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(tracked.read_text(), "value = 1\n")
        self.assertEqual((untracked.read_bytes(), untracked.stat().st_mtime_ns), before)

    def test_badly_formatted_untracked_unit_config_leaves_lint_green(self) -> None:
        self.use_real_toml_tools()
        unit = self.root / ".unit.toml"
        _ = unit.write_text('plan="standby"\nresponsibilities=[]\n')
        before = unit.read_bytes(), unit.stat().st_mtime_ns
        result = self.invoke_taplo_at(self.root / "src", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((unit.read_bytes(), unit.stat().st_mtime_ns), before)

    def test_badly_formatted_tracked_toml_with_spaces_and_newlines_still_fails_lint(self) -> None:
        self.use_real_toml_tools()
        tracked = self.root / "tracked file\nwith newline.toml"
        _ = tracked.write_text('value=1\n')
        self.run_git("add", "--force", "--", tracked.name)
        for arguments in (("lint", "sample"), ("lint", "--check")):
            with self.subTest(arguments=arguments):
                result = self.invoke_verify(*arguments, cwd=self.root / "src")
                diagnostics = (self.root / support.TAPLO_RESULTS_FILE).read_text(encoding="utf-8")
                failure = result.stdout + result.stderr + "\nTaplo results:\n" + diagnostics
                self.assertNotEqual(result.returncode, 0, failure)
                self.assertIn(
                    r"verify.sh: tracked file\nwith newline.toml: TOML is invalid or not properly formatted.",
                    result.stdout + result.stderr, failure,
                )

    def test_fix_mode_formats_tracked_toml_and_preserves_untracked_unit_config(self) -> None:
        self.use_real_toml_tools()
        tracked, untracked = self.root / "tracked.toml", self.root / ".unit.toml"
        _ = tracked.write_text('value=1\n')
        _ = untracked.write_text('plan="standby"\nresponsibilities=[]\n')
        self.run_git("add", "--force", "--", tracked.name)
        before = untracked.read_bytes(), untracked.stat().st_mtime_ns
        result = self.invoke_workspace_taplo()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(tracked.read_text(), 'value = 1\n')
        self.assertEqual((untracked.read_bytes(), untracked.stat().st_mtime_ns), before)

    def test_tracked_files_outside_taplo_include_or_inside_exclude_stay_untouched(self) -> None:
        self.use_real_toml_tools()
        _ = (self.root / "taplo.toml").write_text(
            'include = ["included.toml", "excluded.toml"]\nexclude = ["excluded.toml"]\n')
        included = self.root / "included.toml"
        excluded = self.root / "excluded.toml"
        outside = self.root / "nested/outside.toml"
        outside.parent.mkdir()
        for path in (included, excluded, outside):
            _ = path.write_text('value=1\n')
        self.run_git("add", "--force", "--", included.name, excluded.name, str(outside.relative_to(self.root)))
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (excluded, outside)}
        result = self.invoke_workspace_taplo()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(included.read_text(), 'value = 1\n')
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before}, before)

    def test_no_tracked_toml_skips_taplo_without_scanning_untracked_files(self) -> None:
        self.use_real_toml_tools()
        self.run_git("rm", "--cached", "--", "Cargo.toml", "taplo.toml")
        _ = (self.root / ".unit.toml").write_text('plan="standby"\nresponsibilities=[]\n')
        self.write_shell(self.root / "bin/taplo", 'echo "taplo must not run" >&2\nexit 97\n')
        result = self.invoke_taplo_at(self.root, "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("taplo must not run", result.stdout + result.stderr)
        result = self.invoke_workspace_taplo()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def invoke_lint_sequence(
        self, *, held: bool = False, check: bool = False, copied: Path | None = None,
        late_hold: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run the production sequence with the fixture tools and a controlled copy return."""
        functions = shell_functions(
            support.VERIFY, "workspace_taplo", "run_lint_held_sequence", "run_lint_sequence",
        )
        script = "set -euo pipefail\n" + functions + r'''
run() { "$@"; }
load_metadata() { :; }
lint_config_enabled() { return 1; }
lint_config_skip_notice() { :; }
lint_copy_begin() { :; }
lint_copy_return() { LINT_COPY_TREE=""; }
lint_rewrite() { "$@"; }
fmt_cargo() { cargo +nightly fmt "$@"; HOLD_LINT=$TEST_LATE_HOLD; }
run_lint_judgment() { cargo clippy --workspace; }
PKG=""
RUN_LOG=""
FEATURE_FLAGS=()
run_lint_sequence
'''
        return subprocess.run(
            ["bash", "-c", script], cwd=self.root / "src",
            env={**self.environment, "WORKSPACE_ROOT": str(self.root / "src"), "HOLD_WAIT_DIR": str(self.root),
                 "HOLD_LINT": str(int(held)), "CHECK_LINT": str(int(check)),
                 "LINT_COPY_TREE": str(copied) if copied else "",
                 "TEST_LATE_HOLD": str(int(late_hold))},
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )

    def test_dot_folder_toml_outside_the_workspace_gets_a_verdict_on_each_lint_sequence(self) -> None:
        self.use_real_toml_tools()
        _ = (self.root / "taplo.toml").write_text(
            'include = ["**/*.toml"]\n\n[formatting]\nreorder_arrays = true\n', encoding="utf-8",
        )
        tracked = self.root / ".claude/config/release.toml"
        tracked.parent.mkdir(parents=True)
        original = 'reorder_arrays = ["z", "a"]\n'
        _ = tracked.write_text(original, encoding="utf-8")
        self.run_git("add", "--force", "--", ".claude/config/release.toml")
        copied = self.root / "lint-copy"
        (copied / ".claude/config").mkdir(parents=True)
        _ = shutil.copy2(self.root / "Cargo.toml", copied / "Cargo.toml")
        _ = shutil.copy2(self.root / "taplo.toml", copied / "taplo.toml")
        copied_toml = copied / ".claude/config/release.toml"
        formatted = 'reorder_arrays = ["a", "z"]\n'
        for label, held, check, copy, late_hold in (
            ("ordinary", False, False, None, False), ("check", False, True, None, False),
            ("held", True, False, None, False), ("held copy", True, False, copied, False),
            ("late hold", False, False, None, True),
        ):
            with self.subTest(path=label):
                _ = tracked.write_text(original, encoding="utf-8")
                _ = copied_toml.write_text(original, encoding="utf-8")
                result = self.invoke_lint_sequence(held=held, check=check, copied=copy, late_hold=late_hold)
                if held and copy is None:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(tracked.read_text(encoding="utf-8"), formatted)
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(
                        "verify.sh: .claude/config/release.toml: TOML is invalid or not properly formatted.",
                        result.stderr,
                    )
                    self.assertEqual(tracked.read_text(encoding="utf-8"), original)
                if copy is not None:
                    self.assertEqual(copied_toml.read_text(encoding="utf-8"), formatted)

    def test_check_reads_the_worktree_when_a_formatted_copy_is_open(self) -> None:
        self.use_real_toml_tools()
        # Taplo can fail without printing the file name. Keep its real exit status.
        taplo = self.root / "bin/taplo"
        _ = taplo.rename(taplo.with_suffix(".real"))
        self.write_shell(taplo, 'exec "$0.real" "$@" >/dev/null 2>&1\n')
        tracked = self.root / ".claude/config/release.toml"
        tracked.parent.mkdir(parents=True)
        _ = tracked.write_text("value=1\n", encoding="utf-8")
        self.run_git("add", "--force", "--", ".claude/config/release.toml")
        copied = self.root / "lint-copy"
        (copied / ".claude/config").mkdir(parents=True)
        _ = shutil.copy2(self.root / "Cargo.toml", copied / "Cargo.toml")
        _ = shutil.copy2(self.root / "taplo.toml", copied / "taplo.toml")
        _ = (copied / ".claude/config/release.toml").write_text("value = 1\n", encoding="utf-8")
        self.environment["LINT_COPY_TREE"] = str(copied)
        result = self.invoke_taplo_at(self.root / "src", "--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            f"verify.sh: {tracked.relative_to(self.root)}: TOML is invalid or not properly formatted.",
            "verify.sh: TOML check failed; files can be invalid or not properly formatted.",
        ])
        self.assertEqual(tracked.read_text(encoding="utf-8"), "value=1\n")

    def test_taplo_uses_workspace_config_when_lint_starts_in_a_member_directory(self) -> None:
        result = self.invoke_verify("lint", "sample", cwd=self.root / "src")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_workspace_taplo_check()

    def test_taplo_failure_fails_lint_and_names_the_unformatted_file(self) -> None:
        result = self.invoke_verify("lint", "sample", cwd=self.root / "src", taplo_status=7)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_workspace_taplo_check()
        self.assertIn("Cargo.toml is not formatted", result.stdout + result.stderr)
        self.assertFalse((self.root / "runtime/lint-sweep").exists(), "a background sweep can outlive this test")

    def test_unformatted_toml_remains_a_cached_tree_failure(self) -> None:
        cache = self.enable_cache()
        result = self.invoke_verify("lint", "sample", cwd=self.root, taplo_status=1)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cargo.toml is not formatted", result.stdout + result.stderr)
        self.assertEqual(self.taplo_calls(), [
            {"args": ["fmt", "--check", "--", *files], "cwd": str(self.root)}
            for files in (("Cargo.toml", "taplo.toml"), ("Cargo.toml",), ("taplo.toml",))
        ])
        self.assertEqual(len(list(cache.glob("*.fail"))), 1)

        result = self.invoke_verify("lint", "sample", cwd=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL (recorded)", result.stdout)
        self.assertEqual(self.taplo_calls(), [])


if __name__ == "__main__":
    _ = unittest.main()
