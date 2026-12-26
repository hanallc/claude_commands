"""The number of a detached run: its one form, and its reader for a process.

detached_runs.py prints the number in the start message. The scope name of the command has the same number.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sys

from scripts.lib.proc_text import read_proc_text

_FORM = r"[0-9]{8}T[0-9]{6}-(?P<pid>[0-9]+)-[0-9a-f]{4}"
_NUMBER = re.compile(_FORM)
# The run ID of a worker adds its staff ID after the number.
RUN_ID = re.compile(rf"(?P<number>{_FORM})(?:@.*)?")
COMMAND_SCOPE = re.compile(rf"detached-(?:detect|python-tests|other)-(?P<number>{_FORM})\.scope")


@dataclass(frozen=True)
class RunNumber:
    """The number that the start message of a detached run shows."""
    text: str

    def __post_init__(self) -> None:
        if _NUMBER.fullmatch(self.text) is None:
            raise ValueError(f"{self.text} is not a run number")


@dataclass(frozen=True)
class NoRunNumber:
    """The run has no start message, or no process of the run shows its number."""


NO_RUN_NUMBER = NoRunNumber()


def typed_run_number(text: str) -> RunNumber:
    """Read a run number that a person copied from a start message, with or without the staff ID after it."""
    run_id = RUN_ID.fullmatch(text)
    if run_id is None:
        raise ValueError(f"{text or '(nothing)'} is not a run number. Use the number in the start message of the run, "
                         + "for example 20261225T082204-1464073-96dd. A run with no start message has no number")
    return RunNumber(run_id["number"])


def process_run_number(pid: int, proc_root: Path) -> RunNumber | NoRunNumber:
    """Read the number from the command scope that holds the process."""
    try:
        cgroup = read_proc_text(proc_root / str(pid) / "cgroup")
    except OSError:
        return NO_RUN_NUMBER
    for line in cgroup.splitlines():
        if line.startswith("0::"):
            for name in reversed(line.split("/")):
                if (scope := COMMAND_SCOPE.fullmatch(name)) is not None:
                    return RunNumber(scope["number"])
    return NO_RUN_NUMBER


def main(options: list[str]) -> int:
    """Check the values of repeated --replace options for verify.sh."""
    for value in options[1::2]:
        try:
            _ = typed_run_number(value)
        except ValueError as error:
            print(f"verify.sh: --replace {error}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
