"""Each started program has the one form and gives the same result as the program of its name."""

import subprocess
import unittest
from pathlib import Path

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

SCRIPTS = Path(__file__).resolve().parents[1]
FORM = '''#!/usr/bin/env -S ${{HOME}}/.claude/scripts/lib/py
"""Start the program of the same name from its bytecode.

Python compiles the source of the script that it starts each time, but it loads an imported module from bytecode.
This file has the program's name, so the command line and the usage text stay the same.
"""
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {{"__file__": _package_root.name}})
except FileNotFoundError:
    pass

import sys

from scripts.{package}.{name} import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def started_programs() -> list[tuple[Path, Path]]:
    """Pair each started file with the program of the same name in the package above it."""
    return [(started, started.parents[1] / started.name) for started in sorted(SCRIPTS.glob("*/started/*.py"))]


class StartedProgramTests(unittest.TestCase):
    def test_each_started_program_has_the_one_form(self) -> None:
        pairs = started_programs()
        self.assertIn(SCRIPTS / "lib/started/build_folders.py", [started for started, _ in pairs])
        for started, program in pairs:
            with self.subTest(started=started.relative_to(SCRIPTS)):
                self.assertTrue(program.is_file())
                self.assertEqual(started.read_text(), FORM.format(package=program.parent.name, name=program.stem))

    def test_a_started_program_keeps_the_command_line_name_and_the_usage_text(self) -> None:
        # Readers of a command line match the script name, and the usage text names the script.
        for started, program in started_programs():
            with self.subTest(started=started.relative_to(SCRIPTS)):
                self.assertEqual(started.name, program.name)
                started_result, program_result = (
                    subprocess.run([str(SCRIPTS / "lib/py"), str(path), "--help"], capture_output=True, text=True,
                                   check=False, timeout=TEST_HANG_GUARD_SECS) for path in (started, program))
                self.assertEqual(started_result.returncode, 0, started_result.stderr)
                self.assertEqual((started_result.returncode, started_result.stdout, started_result.stderr),
                                 (program_result.returncode, program_result.stdout, program_result.stderr))


if __name__ == "__main__":
    _ = unittest.main()
