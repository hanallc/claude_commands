"""Read and verify Linux process lineages."""
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.lib.process_stat import PROC_ROOT


def process_start_time(pid: int, proc_root: Path = PROC_ROOT) -> str:
    if pid <= 0:
        return ""
    try:
        fields = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else ""
    except (OSError, IndexError):
        return ""


@dataclass(frozen=True)
class ProcessIdentity:
    """Identify one lifetime of a process."""

    pid: int
    start_time: str


def caller_processes(proc_root: Path, pid: int) -> frozenset[ProcessIdentity]:
    """Read the caller and its live ancestors without scanning other processes."""
    lineage: set[ProcessIdentity] = set()
    seen: set[int] = set()
    child_start = float("inf")
    while pid > 0 and pid not in seen:
        seen.add(pid)
        try:
            fields = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
            start = fields[19]
            if fields[0] == "Z" or int(start) > child_start:
                break
            identity = ProcessIdentity(pid, start)
            if process_start_time(pid, proc_root) != start:
                break
            lineage.add(identity)
            pid, child_start = int(fields[1]), int(start)
        except (OSError, ValueError, IndexError):
            break
    return frozenset(lineage)


@dataclass(frozen=True)
class ConfirmedCallerLineage:
    """The caller identity matches the checked process lineage."""

    processes: frozenset[ProcessIdentity]


@dataclass(frozen=True)
class UnavailableCallerLineage:
    """The caller lineage has no verified process identity."""

    reason: str


CallerLineage = ConfirmedCallerLineage | UnavailableCallerLineage


def read_caller_lineage(
        proc_root: Path, pid: int, start_time: str, *,
        read_start: Callable[[int, Path], str] = process_start_time,
        read_processes: Callable[[Path, int], frozenset[ProcessIdentity]] = caller_processes,
) -> CallerLineage:
    """Read the lineage only while the checked caller identity matches."""
    if not start_time or read_start(pid, proc_root) != start_time:
        return UnavailableCallerLineage("the caller start time is unavailable or differs")
    processes = read_processes(proc_root, pid)
    if (ProcessIdentity(pid, start_time) not in processes
            or read_start(pid, proc_root) != start_time):
        return UnavailableCallerLineage("the caller lineage is unavailable or its identity changed")
    return ConfirmedCallerLineage(processes)
