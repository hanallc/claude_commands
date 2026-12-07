"""The foreground process that the add-unit fixture's fake Herdr reports for a pane.

The fake Herdr process imports this small module for each pane process-info call,
so it does not load the whole add-unit test support.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from scripts.herdr.fake_herdr import CommandResponse

FAKE_CLAUDE_PID = 991003


def fixture_foreground(shell: int) -> CommandResponse:
    """Report the shell until the private agent starts."""
    pane_shell = Path(os.environ["STUB_STATE"]) / "pane-shell"
    if pane_shell.exists():
        shell = int(pane_shell.read_text())
    agent_stat = Path(os.environ["HERDR_PROC"]) / str(FAKE_CLAUDE_PID) / "stat"
    running = agent_stat.exists() and int(agent_stat.read_text().rsplit(")", 1)[1].split()[1]) == shell
    pid = FAKE_CLAUDE_PID if running else shell
    command = "claude" if running else "zsh"
    return CommandResponse(code=0, stdout=json.dumps({"result": {"process_info": {
        "shell_pid": shell, "foreground_process_group_id": pid,
        "foreground_processes": [{"pid": pid, "name": command, "argv": [command]}]}}}))
