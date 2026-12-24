"""A test that uses a file which its fixture leaves out must fail with the name of the file."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import override
import unittest

from scripts.lib.helper_tree_test_support import LeftOutFiles, TRAP_ROOT, copy_helpers, helper_files, with_imports
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

COPIED = "scripts/lib/conf.py"
PYTHON = "scripts/lib/atomic_file.py"
SHELL = "scripts/lib/wait.sh"


class LeftOutFilesTests(unittest.TestCase):
    root: Path = Path()
    installed: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="left-out-files-")))
        self.installed = self.root / "home/.claude"

    def result(self, use: Callable[[], object], listed: str = COPIED) -> unittest.TestResult:
        """Run one case that only uses the private copy."""
        list_file = self.root / "files.txt"
        _ = list_file.write_text(listed + "\n")
        traps = self.enterContext(tempfile.TemporaryDirectory(prefix="left-out-traps-", dir=TRAP_ROOT))
        left_out = LeftOutFiles(list_file, Path(traps))

        def case() -> None:
            _ = use()

        test = unittest.FunctionTestCase(case, setUp=lambda: left_out.watch(test))
        _ = copy_helpers(self.root / "home", "scripts/lib", left_out=left_out)
        result = unittest.TestResult()
        _ = test.run(result)
        return result

    def assert_names(self, result: unittest.TestResult, name: str) -> None:
        self.assertEqual(1, len(result.failures), result.errors)
        self.assertEqual([name], result.failures[0][1].splitlines()[-1:])

    def run_accepting_errors(self, *command: str) -> None:
        _ = subprocess.run(command, cwd=self.installed, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def test_a_listed_file_passes(self) -> None:
        result = self.result(lambda: self.assertTrue((self.installed / COPIED).read_text()))
        self.assertTrue(result.wasSuccessful(), result.failures)

    def test_an_import_of_a_listed_file_passes(self) -> None:
        for name in ("scripts/lib/conf_reads.py", "scripts/lib/conf_fixture.py"):  # The second import is in a function.
            with self.subTest(name=name):
                self.assertIn(Path(name), with_imports(frozenset({Path(COPIED)}), helper_files(("scripts/lib",))))
        result = self.result(lambda: self.assertTrue((self.installed / "scripts/lib/conf_fixture.py").read_text()))
        self.assertTrue(result.wasSuccessful(), result.failures)

    def test_a_python_program_that_accepts_the_error_fails(self) -> None:
        code = f"import runpy\ntry:\n    runpy.run_path({PYTHON!r})\nexcept Exception:\n    pass\n"
        self.assert_names(self.result(lambda: self.run_accepting_errors(sys.executable, "-I", "-c", code)), PYTHON)

    def test_a_shell_program_that_accepts_the_error_fails(self) -> None:
        self.assert_names(self.result(lambda: self.run_accepting_errors("bash", "-c", f"(. ./{SHELL}) || true")), SHELL)

    def test_a_read_of_the_text_fails(self) -> None:
        self.assert_names(self.result(lambda: (self.installed / SHELL).read_text()), SHELL)

    def test_a_name_of_no_file_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "scripts/lib/no_such_file.py"):
            _ = self.result(lambda: None, "scripts/lib/no_such_file.py")


if __name__ == "__main__":
    _ = unittest.main()
