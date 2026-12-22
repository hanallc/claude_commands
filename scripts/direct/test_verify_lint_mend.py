"""Check how Verify reports warnings that remain after Mend applies its fixes."""

from __future__ import annotations

import unittest

from scripts.direct import test_verify_lint_berth_copy as berth
from scripts.direct import verify_lint_scope_test_support as support

MEND_WARNING = '''
if arguments[:1] == ["mend"]:
    print("warning: a visibility finding needs a manual fix", file=sys.stderr)
    print("summary: 1 mend warning", file=sys.stderr)
    raise SystemExit(2 if "--fail-on-warn" in arguments else 0)
'''


class VerifyLintMendTests(support.VerifyLintScopeFixture):
    def test_mend_warning_with_no_automatic_fix_fails_lint(self) -> None:
        self.write_executable(self.root / "bin" / "cargo-stub", support.CARGO_STUB + MEND_WARNING)
        result = self.invoke_verify("lint", "sample", cwd=self.root)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("cargo mend left warnings with no automatic fix", output)
        self.assertNotIn("rolled its rewrites back", output)
        self.assertEqual(self.calls("mend"), [["--all-targets", "--workspace", "--fix", "--fail-on-warn"]])
        self.assertEqual(self.calls("clippy"), [])

    def test_clean_mend_passes_lint(self) -> None:
        _ = self.verify("lint", "sample")
        self.assertEqual(self.calls("mend"), [["--all-targets", "--workspace", "--fix", "--fail-on-warn"]])


class VerifyLintMendCopyTests(unittest.TestCase):
    def test_mend_returns_copy_edits_before_failing_on_warnings(self) -> None:
        fixture_type = berth.VerifyLintBerthCopyTests
        self.addCleanup(fixture_type.doClassCleanups)
        fixture_type.setUpClass()
        fixture = fixture_type()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        cargo = fixture.root / "bin" / "cargo-stub"
        _ = cargo.write_text(cargo.read_text(encoding="utf-8") + MEND_WARNING, encoding="utf-8")
        fixed = "pub(crate) fn value() -> u8 { 1 }\n"
        status, output = fixture.lint({"src/lib.rs": fixed})
        self.assertEqual(status, 1, output)
        self.assertIn("cargo mend left warnings with no automatic fix", output)
        self.assertEqual(fixture.text("src/lib.rs"), fixed)
        self.assertEqual(len(fixture.calls("mend")), 1)
        fixture.assert_copy_removed(output)


if __name__ == "__main__":
    _ = unittest.main()
