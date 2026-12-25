"""A test that uses a file which its fixture leaves out must fail with the name of the file."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import override
import unittest

from scripts.build_queue.admission_code import ADMISSION_CODE_PATHS
from scripts.lib.helper_tree_test_support import LeftOutFiles, SOURCE, TRAP_ROOT, VERIFY_HELPERS, copy_helpers, helper_files, with_imports
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

COPIED = "scripts/lib/conf.py"
PYTHON = "scripts/lib/atomic_file.py"
SHELL = "scripts/lib/wait.sh"
DOC_LIST = SOURCE / "scripts/direct/verify_doc_helper_files.txt"
# A shell program names a folder in a variable or a substitution, then the program: "$ROOT/lib/dev_shell.py".
PROGRAM_PATH = re.compile(r"""(?:\$\w+|[)}])"?((?:/[\w.-]+)*/[\w-]+\.(?:py|sh))\b""")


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

    def test_the_doc_list_names_each_file_of_the_admission_code_version(self) -> None:
        # The queue client reads each of these files by path, so an import alone does not keep them in the copy.
        listed = DOC_LIST.read_text(encoding="utf-8").splitlines()
        self.assertEqual([], sorted({f"scripts/{name}" for name in ADMISSION_CODE_PATHS}.difference(listed)), f"Add to {DOC_LIST}.")

    def test_the_doc_list_names_each_program_that_a_shell_program_opens_by_path(self) -> None:
        # Without its line, such a program is in the copy only while another program imports it.
        files = helper_files(VERIFY_HELPERS)
        listed = frozenset(map(Path, DOC_LIST.read_text(encoding="utf-8").splitlines()))
        copied = with_imports(listed, files)
        found: set[str] = set()
        for shell in copied:
            if shell.suffix == ".py" or not (SOURCE / shell).is_file():
                continue
            for line in (SOURCE / shell).read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith("#"):
                    continue
                for match in PROGRAM_PATH.finditer(line):
                    opened: str = match.group(1)
                    # The last folder and the name find the program; a path with no folder gives only the name.
                    tail = "/" + "/".join(part for part in opened.split("/")[-2:] if part.strip("."))
                    found.update(f"{program}: {shell} opens it by path" for program in copied - listed
                                 if f"/{program}".endswith(tail))
        if found:
            self.fail("\n".join((f"Add each program to {DOC_LIST}:", *sorted(found))))

    def test_a_name_of_no_file_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "scripts/lib/no_such_file.py"):
            _ = self.result(lambda: None, "scripts/lib/no_such_file.py")


if __name__ == "__main__":
    _ = unittest.main()
