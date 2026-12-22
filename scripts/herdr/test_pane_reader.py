"""Test how the pane reader identifies interactive Codex commands."""
import unittest

from scripts.herdr import pane_reader


class CodexCommandTests(unittest.TestCase):
    def test_update_is_a_command_before_the_separator_and_a_prompt_after_it(self) -> None:
        self.assertFalse(pane_reader.interactive_codex(["-c", "a=b", "update", "--force"]))
        self.assertTrue(pane_reader.interactive_codex(["--", "update"]))
