"""Read process arguments and identify detached run supervisors."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import subprocess

from scripts.lib import conf


PROC_DIR = Path("/proc")


@dataclass(frozen=True)
class ProcessCommandText:
    """The process command from ps has no argument boundaries."""
    text: str


@dataclass(frozen=True)
class ProcessArgumentsUnavailable:
    """The process arguments are unavailable."""


@dataclass(frozen=True)
class ProcessAbsent:
    """The process check found no process."""


def process_args(pid: int) -> list[str] | ProcessCommandText | ProcessArgumentsUnavailable | ProcessAbsent:
    """Read the process arguments or report absence or failure."""
    if Path("/proc/self").exists():
        process = Path(f"/proc/{pid}")
        parts = _proc_args(process)
        return parts if any(parts) else _empty_arguments(process)
    timeout = conf.read("detached_runs").whole("process_check_seconds")
    try:
        shown = subprocess.run(["ps", "-p", str(pid), "-o", "args="],
                               capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ProcessArgumentsUnavailable()
    command = shown.stdout.strip()
    if shown.returncode == 1 and not command and not shown.stderr.strip():
        return ProcessAbsent()
    if shown.returncode or not command or (command.startswith("(") and command.endswith(")")):
        return ProcessArgumentsUnavailable()
    return ProcessCommandText(command)


def _proc_args(process: Path) -> list[str]:
    try:
        return (process / "cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return []


_KERNEL_THREAD_FLAG = 0x00200000  # PF_KTHREAD in include/linux/sched.h


def _empty_arguments(process: Path) -> ProcessArgumentsUnavailable | ProcessAbsent:
    """Keep a live user process with empty arguments possibly live.

    The kernel shows empty arguments while an exec is in progress, and Popen returns before the exec ends.
    A kernel thread has empty arguments for its whole life, so it is never the recorded process.
    """
    try:
        fields = (process / "stat").read_text(errors="replace").rpartition(")")[2].split()
    except OSError:
        return ProcessAbsent()
    # After the command name: field 3 is the state and field 9 is the flags.
    if len(fields) < 7 or fields[0] in ("Z", "X") or not fields[6].isdecimal() or int(fields[6]) & _KERNEL_THREAD_FLAG:
        return ProcessAbsent()
    return ProcessArgumentsUnavailable()


def _command_match(pid: int, command: Sequence[str]) -> bool | ProcessArgumentsUnavailable:
    if pid <= 0 or not command:
        return False
    return _arguments_match(process_args(pid), command)


def _arguments_match(observed: list[str] | ProcessCommandText | ProcessArgumentsUnavailable | ProcessAbsent,
                     command: Sequence[str]) -> bool | ProcessArgumentsUnavailable:
    if isinstance(observed, ProcessAbsent):
        return False
    if isinstance(observed, ProcessArgumentsUnavailable):
        return observed
    separator = " " if isinstance(observed, ProcessCommandText) else "\0"
    parts = observed.text.split(" ") if isinstance(observed, ProcessCommandText) else observed

    def matches(index: int, expected: Sequence[str]) -> bool:
        if not expected:
            return not isinstance(observed, ProcessCommandText) or index == len(parts)
        ends = range(index + 1, len(parts) + 1) if isinstance(observed, ProcessCommandText) else (index + 1,)
        for end in ends:
            actual = separator.join(parts[index:end])
            if (actual == expected[0] or Path(actual).resolve() == Path(expected[0]).resolve()) and matches(end, expected[1:]):
                return True
        return False

    return any(Path(part).name == Path(command[0]).name and matches(index + 1, command[1:])
               for index, part in enumerate(parts) if part)


def _possibly_live(match: bool | ProcessArgumentsUnavailable) -> bool:
    return match is not False


def runs_command(pid: int, command: Sequence[str]) -> bool:
    """Keep the command live when its arguments are unavailable."""
    return _possibly_live(_command_match(pid, command))


@dataclass(frozen=True)
class ProcessTableUnavailable:
    """This machine has no /proc process table."""


def waiter_record(arguments: Sequence[str]) -> Path | None:
    """Read the record argument in the shell waiter's command line."""
    parts = tuple(arguments)
    if parts and not parts[-1]:
        parts = parts[:-1]
    if len(parts) < 4 or Path(parts[0]).name not in ("sh", "bash") or Path(parts[1]).name != "detached_wait.sh":
        return None
    return Path(parts[2]) if parts[2] else None


def supervisor_record(arguments: Sequence[str]) -> Path | None:
    """Read the record from a waiter or an older Python supervisor."""
    if (record := waiter_record(arguments)) is not None:
        return record
    for index, part in enumerate(arguments[:-2]):
        if Path(part).name == "detached_runs.py" and arguments[index + 1] == "supervise" and arguments[index + 2]:
            return Path(arguments[index + 2])
    return None


def supervisor_records(processes: Path = PROC_DIR) -> dict[Path, frozenset[int]] | ProcessTableUnavailable:
    """Map each record that a live supervisor names to the supervisor process IDs.

    A test passes a folder of links to its own processes, so the scan reads no other process.
    """
    if not (PROC_DIR / "self").exists():
        return ProcessTableUnavailable()
    found: dict[Path, set[int]] = {}
    for process in processes.iterdir():
        if not process.name.isdecimal():
            continue
        if (record := supervisor_record(_proc_args(process))) is not None:
            found.setdefault(record.resolve(), set()).add(int(process.name))
    return {path: frozenset(pids) for path, pids in found.items()}


def supervisor_match(pid: int, record_path: Path) -> bool | ProcessArgumentsUnavailable:
    """Match the supervisor and its record when the process arguments are available."""
    if pid <= 0:
        return False
    observed = process_args(pid)
    if isinstance(observed, ProcessArgumentsUnavailable):
        return observed
    if isinstance(observed, ProcessAbsent):
        return False
    path = record_path.resolve()
    if isinstance(observed, list):
        record = supervisor_record(observed)
        return record is not None and record.resolve() == path
    # ps does not preserve argument boundaries. Match the record as one field.
    command, _, delay = observed.text.rpartition(" ")
    if delay and command.endswith(" " + str(path)):
        executable, _, script = command[:-(len(str(path)) + 1)].partition(" ")
        if Path(executable).name == "sh" and Path(script).name == "detached_wait.sh":
            return True
    return _arguments_match(observed, ["detached_runs.py", "supervise", str(path)])


def supervises(pid: int, record_path: Path) -> bool:
    """Keep the supervisor live when its arguments are unavailable."""
    return _possibly_live(supervisor_match(pid, record_path))
