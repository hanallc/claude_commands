"""Prove the start of a staff session from a native hook."""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Literal

from scripts.lib import agent_program
from scripts.message import session_records
from scripts.production import staff


def record_hook_start(session: str, family: Literal["claude", "codex"]) -> None:
    """Read the native process for a test producer or a saved exit."""
    from scripts.production.development_roles import is_test_role

    try:
        row = staff.local_snapshot().by_current_session(session)
        if row is None:
            return
        test_producer = row.kind == "producer" and is_test_role(row.name)
        if not test_producer and not isinstance(row.exited, staff.Exited):
            return

        from scripts.agents import pane_record

        is_agent = agent_program.is_claude_process if family == "claude" else agent_program.is_codex_process
        pid = os.getppid()
        for _ in range(32):
            if pid <= 1 or not (started := session_records.process_start(pid)):
                return
            if is_agent(pane_record.process_arguments(pid)):
                if family != "claude" or staff.runtime_id(pid) == session:
                    generation = staff.SessionProcessGeneration(pid, started)
                    staff.record_start(staff.ProvedSessionStart(
                        row.id, staff.native_id(session), generation, family if test_producer else "unproved"))
                return
            pid = pane_record.process_parent(pid)
    except (staff.StaffAbsent, staff.StaffSlotBusy, ProcessLookupError):
        return
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, staff.StaffRefused) as error:
        print(f"staff start: {error}", file=sys.stderr)
