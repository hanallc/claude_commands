"""Check the command in the refusal against both CLI parsers."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import re
import shlex
import unittest

from scripts.copies import copies
from scripts.lib.python_startup.sitecustomize import MULTI_TEST_REFUSAL
from scripts.production import gate


class MultiTestRefusalTests(unittest.TestCase):
    def test_refusal_names_a_command_both_parsers_accept(self) -> None:
        launcher, script, *arguments = shlex.split(MULTI_TEST_REFUSAL.splitlines()[-1])
        self.assertEqual(launcher, "~/.claude/scripts/lib/py")
        self.assertEqual(script, "~/.claude/scripts/copies/copies.py")
        separator = arguments.index("--")
        copy_args = copies.parse_copy_arguments(arguments)

        help_text = io.StringIO()
        with redirect_stdout(help_text), self.assertRaises(SystemExit) as help_exit:
            _ = copies.parse_copy_arguments([arguments[0], "--help"])
        self.assertEqual(help_exit.exception.code, 0)
        usage = help_text.getvalue().split("\n\n", 1)[0]
        copy_options = set(re.findall(r"(?<![\w-])--[\w-]+", usage))
        for word in arguments[1:separator]:
            if word.startswith("--"):
                self.assertIn(word.split("=", 1)[0], copy_options)

        gate_launcher, gate_script, *gate_args = copies.command_tail(copy_args.command)
        self.assertEqual(gate_launcher, "./scripts/lib/py")
        self.assertEqual(gate_script, copies.GATE_SCRIPT)
        _ = gate.parse_gate_arguments(gate_args, argparse.ArgumentParser(allow_abbrev=False), repo_default=".")
