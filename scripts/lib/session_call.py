"""Tell a call that a Claude session typed in its shell from a call that another program makes (List 1079)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess

from scripts.lib import conf

# Only these programs stand between a Claude session and a call that the session typed.
SESSION_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash"})
SESSION_PROGRAM = "claude"
PROC_DIR = Path("/proc")


@dataclass(frozen=True)
class ParentProcess:
    """The parent of a process and the program name of the process."""

    parent: int
    program: str


def typed_by_session(pid: int) -> bool:
    """Only shells stand between the call and its Claude session, so the session typed the call.

    A call that another program makes, such as a Python gate that runs verify.sh, is not typed.
    """
    current = pid
    seen: set[int] = set()
    # The walk ends at the first process seen twice, so a parent chain that changes during the read cannot loop.
    while current not in seen:
        seen.add(current)
        process = parent_process(current)
        if process is None:
            return False
        if current != pid:
            name = Path(process.program).name.removeprefix("-")
            if name == SESSION_PROGRAM:
                return True
            if name not in SESSION_SHELL_PROGRAMS:
                return False
        if process.parent <= 1:
            return False
        current = process.parent
    return False


def parent_process(pid: int) -> ParentProcess | None:
    """Read the parent and program name from /proc, or from ps where /proc is absent (macOS)."""
    if (PROC_DIR / "self").exists():
        try:
            stat = (PROC_DIR / str(pid) / "stat").read_text(errors="replace")
        except OSError:
            return None
        program = stat.partition("(")[2].rpartition(")")[0]
        fields = stat.rpartition(")")[2].split()
        if len(fields) < 2 or not fields[1].isdecimal():
            return None
        return ParentProcess(int(fields[1]), program)
    try:
        limit = conf.read("detached_runs").whole("process_check_seconds")
        read = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True,
                              check=True, timeout=limit)
    except (OSError, conf.Unusable, subprocess.SubprocessError):
        return None
    parent, _, program = read.stdout.strip().partition(" ")
    if not parent.isdecimal():
        return None
    return ParentProcess(int(parent), program.strip())
