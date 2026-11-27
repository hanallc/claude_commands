"""Send natedev memory stop notices from the minute sample."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
import re

from scripts.build_hold.override_guard import SharedStateRefused, shared_state_access
from scripts.build_queue import admission_records as records, queue_snapshot
from scripts.buildlog import memory, store
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.display_text import display_field


KERNEL_VICTIM = re.compile(r",task=(.*?),pid=([0-9]+)(?:,|$)")
RECIPIENTS = ("bob", "builds")


@dataclass(frozen=True)
class MemoryStop:
    entry: memory.JournalEntry
    source: str
    command: str
    pid: int


class HistoryUnreadable(Enum):
    QUEUE = "Queue history was not readable."
    SAMPLE = "Sample history was not readable."


def journal_stop(entry: memory.JournalEntry) -> MemoryStop | None:
    message = entry.message
    if message is None or not entry.boot_id:
        return None
    if entry.unit == "earlyoom.service":
        kill = memory.parse_earlyoom_kill(entry.at, message)
        return MemoryStop(entry, "earlyoom", kill.command, kill.pid) if kill is not None else None
    if entry.transport != "kernel" or not message.startswith("oom-kill:"):
        return None
    if (victim := KERNEL_VICTIM.search(message)) is None:
        return None
    fields = message.removeprefix("oom-kill:").split(",")
    if "global_oom" in fields:
        source = "Kernel global OOM"
    elif ("constraint=CONSTRAINT_MEMCG" in fields and (limit := memory.OOM_MEMCG.search(message)) is not None
          and f"/sys/fs/cgroup{limit.group(1)}" == str(memory.builds_path())):
        source = "builds.slice MemoryMax"
    else:
        return None
    return MemoryStop(entry, source, victim.group(1), int(victim.group(2)))


def killed_steps(directory: Path, start: float, end: float) -> list[tuple[float, str]]:
    """Read queue deaths in the journal window without assigning a cause."""
    def reached(row: dict[str, object]) -> bool:
        at = row.get("at")
        return not isinstance(at, (int, float)) or at >= start

    killed: list[tuple[float, str]] = []
    rows = store.locked_rows_in_order(directory / "queue_times.jsonl", reached,
                                     lambda line: b'"ended"' in line and b'"killed"' in line)
    for row in rows:
        at = row.get("ended_at")
        if (row.get("kind") == "ended" and row.get("outcome") == "killed"
                and isinstance(at, (int, float)) and start < at <= end):
            step = display_field(str(row.get("step") or "step unknown"))
            folder = display_field(Path(str(row.get("folder") or "")).name) or "folder unknown"
            killed.append((at, f"{step} in {folder} at {store.utc_iso(at)}"))
    return killed


def sample_boundaries(root: Path, host: str, start: float, now: float) -> list[float]:
    """Use the existing samples to keep a retry in its original window."""
    first, last = store.sample_file(host, start).name, store.sample_file(host, now).name
    lower = datetime.fromisoformat(store.utc_iso(start))
    upper = datetime.fromisoformat(store.utc_iso(now))

    boundaries: list[float] = []
    for path in (root / host).iterdir():
        if not path.match("samples-*.jsonl") or not first <= path.name <= last:
            continue
        for row in store.locked_rows(path):
            at = row.get("at")
            if row.get("kind") != "sample" or not isinstance(at, str):
                continue
            try:
                sample_at = datetime.fromisoformat(at)
            except ValueError:
                continue
            if sample_at.tzinfo is not None and lower < sample_at < upper:
                boundaries.append(sample_at.timestamp())
    return sorted(boundaries)


def join_killed_steps(root: Path, host: str, start: float, now: float,
                      stops: list[MemoryStop]) -> dict[str, list[str]] | HistoryUnreadable:
    try:
        killed = killed_steps(root / "admission", start, now)
    except OSError:
        return HistoryUnreadable.QUEUE
    joined: dict[str, list[str]] = {}
    if not killed:
        return joined
    try:
        boundaries = sample_boundaries(root, host, start, now)
    except OSError:
        return HistoryUnreadable.SAMPLE
    windows: dict[int, list[tuple[float, MemoryStop]]] = {}
    for stop in stops:
        at = stop.entry.at.timestamp()
        windows.setdefault(bisect_left(boundaries, at), []).append((at, stop))
    for ended_at, label in killed:
        choices = windows.get(bisect_left(boundaries, ended_at), [])
        if choices:
            _, closest = min(choices, key=lambda choice: abs(choice[0] - ended_at))
            joined.setdefault(closest.entry.cursor, []).append(label)
    return joined


def step_peak(step: records.RunningStep) -> str:
    reading = step.measured
    if isinstance(reading, records.MeasuredMemory):
        peak = reading.observed_peak
        if isinstance(reading.peak_history, records.PeakDecayed):
            peak = reading.peak_history.peak_bytes
        elif isinstance(reading.peak_history, records.TestPhaseStarted):
            peak = max(peak, reading.peak_history.peak_so_far)
        if peak > 0:
            return f"{peak / memory.GIB:.1f} GiB"
    return "unavailable"


def queue_lines(snapshot: queue_snapshot.QueueSnapshot | queue_snapshot.NoQueueSnapshot,
                stop_at: float, host: str) -> list[str]:
    if isinstance(snapshot, queue_snapshot.NoQueueSnapshot):
        return ["Queue reading unavailable."]
    at = snapshot.written_at
    try:
        written_at = store.utc_iso(at)
    except (OSError, OverflowError, ValueError):
        return ["Queue reading unavailable."]
    relation = ("last reading before the stop" if at < stop_at
                else "reading after the stop" if at > stop_at
                else "reading at the stop")
    lines = [f"Running queue steps from the {relation} ({written_at})."]
    for step in snapshot.inputs.running:
        if (records.execution_host(step, host) != host
                or isinstance(step.measured, (records.CompilerServiceMemory, records.UnownedSliceMemory))):
            continue
        name = display_field(step.step)
        folder = display_field(Path(step.folder).name) or "folder unknown"
        pid = str(step.pid) if isinstance(step.pid, int) else "unknown"
        lines.append(f"- {name} in {folder} (pid {pid}): promise {step.promise / memory.GIB:.1f} GiB, peak {step_peak(step)}")
    if len(lines) == 1:
        lines.append("No running queue steps.")
    return lines


def send_stop(host: str, stop: MemoryStop, snapshot: queue_snapshot.QueueSnapshot | queue_snapshot.NoQueueSnapshot,
              killed: list[str] | HistoryUnreadable) -> bool:
    from scripts.build_queue.admission_service import send_admission_alert

    entry = stop.entry
    text = [f"Memory stop on {host} at {store.utc_iso(entry.at.timestamp())}.",
            f"{stop.source} killed {display_field(stop.command)} (pid {stop.pid})."]
    if killed is not HistoryUnreadable.QUEUE:
        text.extend(queue_lines(snapshot, entry.at.timestamp(), host))
    if isinstance(killed, HistoryUnreadable):
        text.append(killed.value)
    elif killed:
        text.append("Queue steps that ended as killed in this sample window:")
        text.extend(f"- {step}" for step in killed)
    message = "\n".join(text)
    # The sender reserves once-per-key keys across all recipients.
    accepted = [send_admission_alert(recipient, message, once_key=f"memory-stop:{host}:{entry.boot_id}:{entry.cursor}:{recipient}")
                for recipient in RECIPIENTS]
    return all(accepted)


def watch_once(host: str, now: float) -> None:
    """Advance the cursor after both recipients accept every stop in the batch."""
    root = store.root()
    path = root / "memory-stop.cursor"
    if isinstance(shared_state_access(Path(__file__), "buildlog/memory_stop.py", (path,)), SharedStateRefused):
        return
    try:
        cursor = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        cursor = ""
    # Include the saved entry for its time. The first pass only reads the tail.
    start = f"--cursor={cursor}" if cursor else "--lines=1"
    entries = memory.journal_entries([start, f"--until=@{now:.6f}",
                                      "--output-fields=MESSAGE,_SYSTEMD_UNIT,_TRANSPORT"])
    if entries is memory.JournalUnavailable.VALUE:
        raise ValueError("The journal is unavailable.")
    entries = [entry for entry in entries if entry.cursor and entry.at.timestamp() <= now]
    if not entries or entries[-1].cursor == cursor:
        return
    if cursor:
        stops = [stop for entry in entries if entry.cursor != cursor
                 and (stop := journal_stop(entry)) is not None]
        if stops:
            snapshot = queue_snapshot.read_queue_snapshot(root / "admission")
            joined = join_killed_steps(root, host, entries[0].at.timestamp(), now, stops)
            accepted = [send_stop(host, stop, snapshot,
                                  joined.get(stop.entry.cursor, []) if isinstance(joined, dict) else joined)
                        for stop in stops]
            if not all(accepted):
                return
    write_text_atomic(path, entries[-1].cursor + "\n")
