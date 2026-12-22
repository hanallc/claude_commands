"""Test how the pane reader identifies interactive Codex commands."""
import subprocess
import time
from pathlib import Path
from unittest.mock import patch
import unittest

from scripts.herdr import pane_reader
from scripts.lib import testing_marker


class CodexCommandTests(unittest.TestCase):
    def test_update_is_a_command_before_the_separator_and_a_prompt_after_it(self) -> None:
        self.assertFalse(pane_reader.interactive_codex(["-c", "a=b", "update", "--force"]))
        self.assertTrue(pane_reader.interactive_codex(["--", "update"]))


class ShellTerminalTests(unittest.TestCase):
    def test_fixture_pids_never_reach_ps(self) -> None:
        client = pane_reader.HerdrReader("fixture")
        with (patch.object(client, "result") as info, patch.object(pane_reader, "run_program") as ps):
            self.assertIsNone(pane_reader.shell_terminal(client, "worker", 10))
        info.assert_not_called()
        ps.assert_not_called()

    def test_shell_terminal_uses_the_shell_pid_on_both_platforms(self) -> None:
        client = pane_reader.HerdrReader("fixture")
        info = {"process_info": {"shell_pid": 42, "foreground_process_group_id": 43}}
        for tty in ("pts/37", "ttys001"):
            result = subprocess.CompletedProcess[str]([], 0, f"  {tty}\n", "")
            with (self.subTest(tty=tty), patch.object(testing_marker, "active_test_run_folder", return_value=None),
                  patch.object(pane_reader, "proc_root", return_value=Path("/proc")),
                  patch.object(client, "result", return_value=info) as read,
                  patch.object(pane_reader, "run_program", return_value=result) as ps,
                  patch.object(time, "monotonic", return_value=5)):
                self.assertEqual(pane_reader.shell_terminal(client, "worker", 10), Path("/dev") / tty)
                read.assert_called_once_with("pane", "process-info", "--pane", "worker", deadline=10)
                ps.assert_called_once_with(["ps", "-o", "tty=", "-p", "42"], timeout=5)
