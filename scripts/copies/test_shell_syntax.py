"""Check the work and nesting limits of the shell parser."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import cast
import unittest
from unittest.mock import patch

from scripts.copies import shell_syntax


class ShellSyntaxTests(unittest.TestCase):
    def configure_limits(self, *, work: int, depth: int) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (directory / "copies.conf").write_text(
            f"# whole: 1..\nmax_shell_work={work}\n\n"
            + f"# whole: 1..\nmax_syntax_depth={depth}\n"
        )
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(directory)})))

    def test_parser_stops_at_the_configured_work_limit(self) -> None:
        self.configure_limits(work=64, depth=6)
        self.assertEqual(len(shell_syntax.parse("true").commands), 1)
        with self.assertRaisesRegex(shell_syntax.ShellWorkLimit, "work limit"):
            _ = shell_syntax.parse("# " + "x" * 100)

    def test_parser_stops_at_the_configured_nesting_limit(self) -> None:
        self.configure_limits(work=400, depth=2)
        self.assertEqual(len(shell_syntax.parse("(true)").commands), 1)
        with self.assertRaisesRegex(shell_syntax.ShellWorkLimit, "nesting limit"):
            _ = shell_syntax.parse("( ( ( true ) ) )")
