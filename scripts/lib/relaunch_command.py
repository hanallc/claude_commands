"""Name the command lines of a waiting relaunch: Python, or the small shell that waits for it."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

RELAUNCH_SCRIPT = Path(__file__).resolve().with_name("relaunch.py")
WAIT_SCRIPT = Path(__file__).resolve().with_name("relaunch_wait.sh")
WAIT_OPTION = "-p"


def is_relaunch_wait(argv: Sequence[str]) -> bool:
    """Tell whether this shell command waits for the child of a relaunch."""
    return len(argv) > 4 and argv[1] == WAIT_OPTION and Path(argv[2]).name == WAIT_SCRIPT.name


def relaunch_command(argv: Sequence[str]) -> Sequence[str]:
    """Return the Python relaunch command that a waiting shell carries; keep each other command."""
    return argv[3:] if is_relaunch_wait(argv) else argv
