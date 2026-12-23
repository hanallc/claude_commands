"""Send natedev memory stop notices from the minute sample."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import os
from pathlib import Path
import re
import sys

from scripts.alerts import switch
from scripts.build_hold.override_guard import SharedStateRefused, shared_state_access
from scripts.build_queue import admission_alerts, loan_starts
from scripts.buildlog import cgroup_capture, memory, store
from scripts.lib import agent_scope, conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.display_text import display_field
from scripts.lib.python_startup import runtime_test_proof


KERNEL_VICTIM = re.compile(r",task=(.*?),pid=([0-9]+)(?:,|$)")
PROC = Path("/proc")
MACHINE_ID = Path("/etc/machine-id")
JOURNAL_ROOTS = (Path("/var/log/journal"), Path("/run/log/journal"))


@dataclass(frozen=True)
class MemoryStop:
    entry: memory.JournalEntry
    source: str
    command: str
    pid: int
    pane_scope: Path | None = None


@dataclass(frozen=True)
class DirectTestStop:
    """The scope name keeps the agent that started the test. The scope itself is gone."""

    entry: memory.JournalEntry
    unit: str
    program: str


class HistoryUnreadable(Enum):
    QUEUE = "Queue history was not readable."
    SAMPLE = "Sample history was not readable."


def journal_stop(entry: memory.JournalEntry) -> MemoryStop | DirectTestStop | None:
    message = entry.message
    if message is None or not entry.boot_id:
        return None
    if entry.unit == "earlyoom.service":
        kill = memory.parse_earlyoom_kill(entry.at, message)
        return MemoryStop(entry, "earlyoom", kill.command, kill.pid) if kill is not None else None
    if entry.transport != "kernel" or not message.startswith("oom-kill:"):
        return None
    victim = KERNEL_VICTIM.search(message)
    fields = message.removeprefix("oom-kill:").split(",")
    limit = memory.OOM_MEMCG.search(message) if "constraint=CONSTRAINT_MEMCG" in fields else None
    if limit is not None and (unit := runtime_test_proof.direct_test_unit(limit.group(1))):
        program = f"{display_field(victim.group(1))} (pid {victim.group(2)})" if victim is not None else "not known"
        return DirectTestStop(entry, unit, program)
    if victim is None:
        return None
    if "global_oom" in fields:
        source = "Kernel global OOM"
    elif limit is not None:
        if f"/sys/fs/cgroup{limit.group(1)}" == str(memory.builds_path()):
            source = "builds.slice MemoryMax"
        elif (scope := Path(f"/sys/fs/cgroup{limit.group(1)}")).parent.name == agent_scope.agents_slice():
            return MemoryStop(entry, "Agent pane limit", victim.group(1), int(victim.group(2)), scope)
        else:
            return None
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


def queue_lines(directory: Path, stop_at: float) -> list[str]:
    """Name each queue step that ran at the stop, from the admissions and ends in queue_times.jsonl."""
    lower = stop_at - loan_starts.DEFAULT_LOOKBACK_HOURS * 3600
    lines = [f"Queue steps that ran at the stop ({store.utc_iso(stop_at)})."]
    for start in loan_starts.queue_starts(directory, lower, stop_at, running_only=True):
        event = start.event
        name = display_field(str(event.get("step") or "step unknown"))
        folder = display_field(Path(str(event.get("folder") or "")).name) or "folder unknown"
        pid = event.get("pid")
        need = event.get("need")
        need_text = f"{need / memory.GIB:.1f} GiB" if type(need) is int else "not recorded"
        peak = f"{start.peak / memory.GIB:.1f} GiB" if start.peak is not None else "not recorded"
        lines.append(f"- {name} in {folder} (pid {pid if type(pid) is int else 'unknown'}): need {need_text}, peak {peak}")
    if len(lines) == 1:
        lines.append("No running queue steps.")
    return lines


# The Memory stop row on the Alerts page (scripts/alerts/registry.py).
MEMORY_STOP_ALERT = 60


def pane_owner(scope: Path, proc: Path | None = None) -> str:
    """Address the agent session that runs in a pane scope, from a process that is still in it."""
    try:
        pids = (scope / "cgroup.procs").read_text().split()
    except OSError:
        return ""
    for pid in pids:
        try:
            environment = ((proc or PROC) / pid / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        values = dict(item.decode(errors="replace").split("=", 1) for item in environment
                      if item.startswith((b"CODEX_THREAD_ID=", b"CLAUDE_CODE_SESSION_ID=")))
        if thread := values.get("CODEX_THREAD_ID"):
            return f"codex:{thread}"
        if session := values.get("CLAUDE_CODE_SESSION_ID"):
            return f"session:{session}"
    return ""


def format_limit_bytes(size: int) -> str:
    if size < memory.GIB:
        return f"{size / (2**20):g} MiB"
    return f"{size / memory.GIB:g} GiB"


def pane_limit_text(scope: Path) -> str:
    maximum = cgroup_capture.limit_file(scope / "memory.max")
    swap = cgroup_capture.limit_file(scope / "memory.swap.max")
    if maximum == cgroup_capture.UNAVAILABLE or swap == cgroup_capture.UNAVAILABLE:
        return "not known"
    memory_text = "no limit" if maximum == "max" else format_limit_bytes(maximum)
    swap_text = "no swap limit" if swap == "max" else f"{format_limit_bytes(swap)} swap"
    return f"{memory_text} plus {swap_text}"


def send_pane_stop(host: str, stop: MemoryStop, scope: Path) -> bool:
    """Tell the pane owner what the pane limit stopped and why (List 890).

    A pane with no agent session left goes to the unrouted-alerts duty holder.
    """
    from scripts.production import duty_alert, staff

    limit = pane_limit_text(scope)
    entry = stop.entry
    text = (f"Memory stop on {host} at {store.utc_iso(entry.at.timestamp())}.\n"
            f"The agent pane limit ({limit}) stopped {display_field(stop.command)} (pid {stop.pid}) in {scope.name}.\n"
            "Reason: the processes in this pane used more memory than the limit. "
            "The kernel stops the largest process in the pane. The other processes continue.")
    recipient = pane_owner(scope)
    if not recipient:
        duty = duty_alert.recipient(staff.Duty.UNROUTED_ALERTS)
        recipient, text = duty.address, duty.message(f"No agent session is left in the pane.\n{text}")
    return admission_alerts.send_admission_alert(recipient, text, once_key=f"memory-stop:{host}:{entry.boot_id}:{entry.cursor}:pane")


def send_direct_test_stop(host: str, stop: DirectTestStop) -> bool:
    """Tell the agent that its direct test used too much memory (List 6147).

    A test with no running agent goes to the unrouted-alerts duty holder. The scope name is the key,
    so a stop that kills more than one process sends one message.
    """
    from scripts.herdr import herdr
    from scripts.production import duty_alert, staff

    recipient = runtime_test_proof.direct_test_agent(stop.unit)
    family, _, session = recipient.partition(":")
    member = staff.snapshot().by_current_session(session) if session else None
    agent = display_field(member.name) if member is not None else "an unknown agent"
    limit = format_limit_bytes(conf.read("test_times").whole("direct_test.memory_limit_mib") * 2**20)
    text = (f"Memory stop on {host} at {store.utc_iso(stop.entry.at.timestamp())}.\n"
            f"The system stopped a direct test of {agent}. The test used more memory than its limit of {limit}.\n"
            f"Stopped program: {stop.program}.\n"
            "Run this test through the build queue. It gets more memory there.")
    if not session or isinstance(herdr.read_conversation(session, "codex" if family == "codex" else "claude"),
                                 herdr.StoppedConversation):
        duty = duty_alert.recipient(staff.Duty.UNROUTED_ALERTS)
        recipient, text = duty.address, duty.message(text)
    return admission_alerts.send_admission_alert(recipient, text, once_key=f"memory-stop:{host}:{stop.unit}")


def send_stop(host: str, stop: MemoryStop | DirectTestStop, directory: Path, killed: list[str] | HistoryUnreadable) -> bool:
    """Report one memory stop. A switched-off alert counts as sent."""
    from scripts.production import duty_alert, staff

    if not switch.allowed(MEMORY_STOP_ALERT):
        return True
    if isinstance(stop, DirectTestStop):
        return send_direct_test_stop(host, stop)
    if stop.pane_scope is not None:
        return send_pane_stop(host, stop, stop.pane_scope)
    entry = stop.entry
    text = [f"Memory stop on {host} at {store.utc_iso(entry.at.timestamp())}.",
            f"{stop.source} killed {display_field(stop.command)} (pid {stop.pid})."]
    if killed is not HistoryUnreadable.QUEUE:
        try:
            text.extend(queue_lines(directory, entry.at.timestamp()))
        except OSError:
            text.append(HistoryUnreadable.QUEUE.value)
    if isinstance(killed, HistoryUnreadable):
        text.append(killed.value)
    elif killed:
        text.append("Queue steps that ended as killed in this sample window:")
        text.extend(f"- {step}" for step in killed)
    duty = staff.Duty.MACHINE_OUTAGE_ALERTS
    try:
        recipient = duty_alert.recipient(duty)
    except (OSError, ValueError) as error:
        print(f"Memory stop: cannot route the alert: {error}", file=sys.stderr)
        return False
    return admission_alerts.send_admission_alert(recipient.address, recipient.message("\n".join(text)),
                                once_key=f"memory-stop:{host}:{entry.boot_id}:{entry.cursor}:{duty}")


def active_journal_files() -> list[Path]:
    """Name the open system journal when this user can read it; kernel and earlyoom stops are there.

    journalctl fails on a named file it cannot read, but skips unreadable files it finds itself.
    """
    try:
        machine = MACHINE_ID.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    return [path for root in JOURNAL_ROOTS
            if machine and (path := root / machine / "system.journal").is_file() and os.access(path, os.R_OK)]


def watch_once(host: str, now: float) -> None:
    """Advance the cursor after the duty holder accepts every stop in the batch."""
    root = store.root()
    path = root / "memory-stop.cursor"
    if isinstance(shared_state_access(Path(__file__), "buildlog/memory_stop.py", (path,)), SharedStateRefused):
        return
    try:
        cursor = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        cursor = ""
    # Include the saved entry for its time. The first pass only reads the tail.
    args = [f"--cursor={cursor}" if cursor else "--lines=1", f"--until=@{now:.6f}",
            "--output-fields=MESSAGE,_SYSTEMD_UNIT,_TRANSPORT"]
    active = [f"--file={path}" for path in active_journal_files()]
    entries = memory.journal_entries([*args, *active])
    if active and cursor and isinstance(entries, list) and (not entries or entries[0].cursor != cursor):
        # A rotation moved the saved entry into an archived file. Read all system files once.
        # --system keeps the saved cursor in a system file; a user journal cursor made each pass read all files.
        entries = memory.journal_entries([*args, "--system"])
    if isinstance(entries, memory.JournalReadFailure):
        raise ValueError(entries.reason)
    entries = [entry for entry in entries if entry.cursor and entry.at.timestamp() <= now]
    if not entries or entries[-1].cursor == cursor:
        return
    if cursor:
        stops = [stop for entry in entries if entry.cursor != cursor
                 and (stop := journal_stop(entry)) is not None]
        if stops:
            joined = join_killed_steps(root, host, entries[0].at.timestamp(), now,
                                       [stop for stop in stops if isinstance(stop, MemoryStop)])
            accepted = [send_stop(host, stop, root / "admission",
                                  joined.get(stop.entry.cursor, []) if isinstance(joined, dict) else joined)
                        for stop in stops]
            if not all(accepted):
                return
    write_text_atomic(path, entries[-1].cursor + "\n")
