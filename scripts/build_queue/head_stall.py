"""Alert once when the queue head waits while holders keep memory and nothing starts.

Also alert once when local steps wait because /build is below its free space floor.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import cast

from scripts.alerts import switch
from scripts.build_queue import admission_records as records
from scripts.build_queue.queue_evidence import gib
from scripts.build_queue.queue_snapshot import QueueSnapshot, read_queue_snapshot
from scripts.buildlog import store
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint import memory_admit as gate
from scripts.production import duty_alert, staff

SENDER = "head-stall watch"
# The Queue head stall, /build space low and /build space clear rows on the Alerts page (scripts/alerts/registry.py).
STALL_ALERT = 16
SPACE_LOW_ALERT = 56
SPACE_CLEAR_ALERT = 57
PROC = gate.PROC

ALERT_DUTY = staff.Duty.BUILD_QUEUE_ALERTS


@dataclass(frozen=True)
class CompleteCompilerScan:
    """The capture has no unreadable compiler readings."""


@dataclass(frozen=True)
class UnreadableCompilers:
    count: int


@dataclass(frozen=True)
class CompilerScanCountUnavailable:
    """The alert cannot count the unreadable compilers."""


type CompilerScan = CompleteCompilerScan | UnreadableCompilers | CompilerScanCountUnavailable


@dataclass(frozen=True)
class HolderAdmissionUnavailable:
    """The snapshot has no admission time for the holder."""


@dataclass(frozen=True)
class Holder:
    step: str
    folder: str
    pid: int | records.PidNotRecorded
    promise: int
    used: int | records.RunUseUnavailable
    held_for: float | HolderAdmissionUnavailable


@dataclass(frozen=True)
class AgentScope:
    """One agent session scope: its largest process and the scope's working set plus swap."""
    pid: int
    program: str
    bytes: int


@dataclass(frozen=True)
class OutsideShortfall:
    """The head needs more than natedev has with zero build use, so no queue event ends the wait (List 2856)."""
    room: int
    agents: int | None = None
    largest: tuple[AgentScope, ...] = ()


# What the duty holder does at once when no queue event ends the wait (producer, List 2856).
ACT_NOW = ("Act now:",
           "1. Read the live queue: admission_client.py explain.",
           "2. Find the holds and the largest memory users: the holds in the queue and the agent sessions above.",
           "3. Send a stop request to the owner of each.")

# The alert names this many agent sessions, largest first.
LARGEST_AGENT_SCOPES = 3


@dataclass(frozen=True)
class HeadStall:
    """The head waited at least the limit, steps hold memory, and no step started in that time."""
    last_start: float
    step: str
    folder: str
    pid: int
    need: int
    waited: float
    quiet: float
    holders: tuple[Holder, ...]
    compiler_scan: CompilerScan
    build_space: records.BuildSpaceHold | records.NoBuildSpaceHold = records.NoBuildSpaceHold()
    # With no step of ours running, the memory that agent sessions hold, working set plus swap (List 2671).
    agents: int | None = None
    shortfall: OutsideShortfall | None = None


@dataclass(frozen=True)
class NoStall:
    pass


@dataclass(frozen=True)
class SpaceHold:
    """/build is below its free space floor and local steps wait."""
    free_gib: int
    floor_gib: int
    step: str
    folder: str
    need: int
    waiting: int


@dataclass(frozen=True)
class NoSpaceHold:
    pass


@dataclass(frozen=True)
class SpaceAlert:
    """One low space period: when it began, its floor, and who got its alert and its clear line."""
    since: float
    floor_gib: int
    alerted: dict[str, float]
    cleared: dict[str, float]


@dataclass(frozen=True)
class NoSpaceAlert:
    pass


@dataclass(frozen=True)
class StallPaths:
    admission: Path
    state: Path


def default_paths() -> StallPaths:
    return StallPaths(store.root() / "admission", store.root() / "head_stall.json")


@dataclass(frozen=True)
class _TimesScan:
    """How far the last pass read queue_times.jsonl, and the newest admission with memory need it found."""
    inode: int
    end: int
    tail: int
    admitted: float
    admitted_line: int


def _newest_admission(data: bytes, start: int) -> tuple[float, int] | None:
    position = len(data)
    for line in reversed(data.split(b"\n")):
        position -= len(line)
        line_start = start + position
        position -= 1
        if b'"kind":"admitted"' not in line:
            continue
        try:
            row = cast(object, json.loads(line.decode(errors="replace")))
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        fields = cast(dict[str, object], row)
        if fields.get("kind") != "admitted":
            continue
        value, need = fields.get("admitted_at"), fields.get("need")
        if isinstance(value, (int, float)) and isinstance(need, int) and need > 0:
            return float(value), line_start
    return None


def _saved_scan(path: Path) -> _TimesScan | None:
    try:
        row = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    fields = cast(dict[str, object], row)
    inode, end, tail, admitted, line = (fields.get(key) for key in ("inode", "end", "tail", "admitted", "admitted_line"))
    if not (type(inode) is int and type(end) is int and type(tail) is int and type(line) is int
            and isinstance(admitted, (int, float))):
        return None
    return _TimesScan(inode, end, tail, float(admitted), line)


def _times_scan_path(paths: StallPaths) -> Path:
    return paths.state.with_name(paths.state.stem + "_times.json")


def last_admission(times: Path, settings: conf.ConfigRead, saved: Path | None = None) -> float:
    """The newest admitted time of a step with memory need in the tail of queue_times.jsonl; 0 when none.

    The service admits gate jobs with zero need. These admissions free no memory for the head.
    With a saved scan, read only the bytes added since the last pass. A new file or a shorter file is read again.
    """
    tail = settings.whole("head_stall.times_tail_bytes")
    before = _saved_scan(saved) if saved is not None else None
    try:
        with times.open("rb") as stream:
            info = os.fstat(stream.fileno())
            size = info.st_size
            window = max(0, size - tail)
            if before is not None and (before.inode, before.tail) == (info.st_ino, tail) and before.end <= size:
                start = max(before.end, window)
            else:
                before = None
                start = window
            _ = stream.seek(start)
            data = stream.read(size - start)
    except OSError:
        return 0.0
    found = _newest_admission(data, start)
    if found is None and before is not None and before.admitted_line >= window:
        found = (before.admitted, before.admitted_line)
    admitted, line = found if found is not None else (0.0, 0)
    if saved is not None:
        # A cut last row is read again in the next pass.
        end = start + data.rfind(b"\n") + 1 if b"\n" in data else start
        after = _TimesScan(info.st_ino, end, tail, admitted, line)
        if after != before:
            try:
                write_text_atomic(saved, json.dumps(asdict(after), separators=(",", ":")))
            except OSError as error:
                print(f"head-stall watch: queue times scan not saved: {error}", file=sys.stderr)
    return admitted


def _compiler_scan(running: tuple[records.RunningStep, ...]) -> CompilerScan:
    for step in running:
        memory = step.measured
        if not isinstance(memory, records.CompilerServiceMemory):
            continue
        source = memory.anonymous_source
        if isinstance(source, records.ScopeSource):
            if all(isinstance(job.use, records.AnonymousRunUse) for job in memory.jobs):
                return CompleteCompilerScan()
            members = source.members
        else:
            path = gate.builds_slice_cgroup() / "sccache.service" / "cgroup.procs"
            gate.check_memory_reading(path)
            try:
                members = frozenset(int(pid) for pid in path.read_text().split())
            except (OSError, ValueError):
                return CompilerScanCountUnavailable()
        unreadable = 0
        for pid in members:
            scope = gate.named_step_scope(pid, PROC)
            if isinstance(scope, records.ReadingUnavailable) and pid != memory.pid:
                unreadable += 1
            elif isinstance(scope, Path):
                use = gate.process_memory({pid}, PROC).anonymous
                if isinstance(use, records.RunUseUnavailable):
                    unreadable += 1
        # A compiler can end after the capture. A later read cannot prove that the capture was complete.
        return UnreadableCompilers(unreadable) if unreadable else CompilerScanCountUnavailable()
    return CompilerScanCountUnavailable()


def find_stall(snapshot: QueueSnapshot, admitted: float, now: float, limit: float,
               agents: records.MeasuredMemory | records.ReadingUnavailable | None = None) -> HeadStall | NoStall:
    """A head that waits with no step of ours running stalls on memory held outside the queue (List 2671)."""
    inputs = snapshot.inputs
    running = tuple(step for step in inputs.running if step.promise > 0)
    local_rows = (row for _, row in inputs.ordered if gate.can_use_natedev(row))
    disk_hold = inputs.build_space
    if isinstance(disk_hold, records.BuildSpaceHold):
        local = gate.first_queued_waiter((row for row in local_rows
            if records.waiter_owner(row) not in inputs.pending_remote_starts), frozenset())
        if not isinstance(local, gate.QueuedWaiter):
            return NoStall()
        head = local.waiter
    else:
        head = next(local_rows, None)
        if head is None or not running and not isinstance(agents, records.MeasuredMemory):
            return NoStall()
    waited = now - head["since"]
    last_start = max((admitted, *(step.started_at for step in running))) or head["since"]
    quiet = now - last_start
    if waited < limit or quiet < limit:
        return NoStall()
    holders = tuple(Holder(step.step, step.folder, step.pid, step.promise,
                           attributed.use.bytes if isinstance(attributed.use, records.AnonymousRunUse) else attributed.use,
                           max(0.0, now - step.started_at) if step.started_at > 0 else HolderAdmissionUnavailable())
                    for _, step, attributed in gate.attributed_step_uses(inputs) if step.promise > 0)
    outside = (agents.bytes + agents.swap_bytes
               if not running and isinstance(agents, records.MeasuredMemory) and not isinstance(disk_hold, records.BuildSpaceHold)
               else None)
    shortfall = None if isinstance(disk_hold, records.BuildSpaceHold) else _outside_shortfall(snapshot, head["need"])
    return HeadStall(last_start, head.get("step", "step"), head.get("folder", ""),
                     head["pid"], head["need"], waited, quiet, holders, _compiler_scan(inputs.running), disk_hold, outside,
                     shortfall)


def _outside_shortfall(snapshot: QueueSnapshot, need: int) -> OutsideShortfall | None:
    """The room with zero build use: build use and holds return, the reserve and the agents' swap share stay."""
    room = gate.inputs_room(snapshot.inputs, snapshot.policy)
    if not isinstance(room, records.MemoryRoom):
        return None
    without_builds = room.available + room.used - room.safety - room.agent_swap_demand
    return OutsideShortfall(without_builds) if need > without_builds else None


def _largest_process(scope: Path, proc: Path) -> tuple[int, str] | None:
    """The process in the scope with the most resident plus swapped memory, and its program name."""
    sized: list[tuple[int, int]] = []
    try:
        pids = [int(pid) for pid in (scope / "cgroup.procs").read_text().split()]
    except (OSError, ValueError):
        return None
    for pid in pids:
        try:
            fields = dict(line.split(":", 1) for line in (proc / str(pid) / "status").read_text().splitlines()
                          if ":" in line)
            kib = sum(int(fields.get(name, "0 kB").split()[0]) for name in ("VmRSS", "VmSwap"))
        except (OSError, ValueError, IndexError):
            continue
        sized.append((kib, pid))
    for _, pid in sorted(sized, reverse=True):
        try:
            return pid, (proc / str(pid) / "comm").read_text().strip()
        except OSError:
            continue
    return None


def largest_agent_scopes(proc: Path) -> tuple[AgentScope, ...]:
    """The agent session scopes that hold the most working set plus swap, largest first."""
    directory = gate.user_manager_cgroup() / "app.slice" / "app-agents.slice"
    sized: list[tuple[int, Path]] = []
    try:
        scopes = sorted(directory.glob("*.scope"))
    except OSError:
        return ()
    for scope in scopes:
        try:
            memory = gate.slice_working_set(scope)
        except (OSError, UnicodeError, ValueError):
            continue
        sized.append((memory.bytes + memory.swap_bytes, scope))
    found: list[AgentScope] = []
    for total, scope in sorted(sized, key=lambda item: -item[0]):
        process = _largest_process(scope, proc)
        if process is not None:
            found.append(AgentScope(*process, total))
        if len(found) == LARGEST_AGENT_SCOPES:
            break
    return tuple(found)


def find_space_hold(snapshot: QueueSnapshot) -> SpaceHold | NoSpaceHold:
    inputs = snapshot.inputs
    space = inputs.build_space
    if not isinstance(space, records.BuildSpaceLow):
        return NoSpaceHold()
    local = [row for _, row in inputs.ordered if gate.can_use_natedev(row)
             and records.waiter_owner(row) not in inputs.pending_remote_starts]
    queued = [row for row in local if isinstance(gate.waiter_state(row), gate.QueuedWaiter)]
    if not queued:
        return NoSpaceHold()
    head = queued[0]
    return SpaceHold(space.free_gib, space.floor_gib, head.get("step", "step"), head.get("folder", ""),
                     head["need"], len(queued))


def fresh_snapshot(paths: StallPaths, now: float, settings: conf.ConfigRead) -> QueueSnapshot | None:
    snapshot = read_queue_snapshot(paths.admission)
    if not isinstance(snapshot, QueueSnapshot) or now - snapshot.written_at > settings.number("silence_seconds"):
        return None
    return snapshot


def stall_in(paths: StallPaths, snapshot: QueueSnapshot | None, now: float, settings: conf.ConfigRead) -> HeadStall | NoStall:
    if snapshot is None:
        return NoStall()
    admitted = last_admission(paths.admission / "queue_times.jsonl", settings, _times_scan_path(paths))
    agents = gate.agents_memory() if not any(step.promise > 0 for step in snapshot.inputs.running) else None
    stall = find_stall(snapshot, admitted, now, settings.number("head_stall_alert_minutes") * 60, agents)
    if isinstance(stall, HeadStall) and stall.shortfall is not None:
        measured = agents if agents is not None else gate.agents_memory()
        total = measured.bytes + measured.swap_bytes if isinstance(measured, records.MeasuredMemory) else None
        stall = replace(stall, shortfall=replace(stall.shortfall, agents=total, largest=largest_agent_scopes(PROC)))
    return stall


def current_stall(paths: StallPaths, now: float) -> HeadStall | NoStall:
    settings = conf.read("build_admission")
    return stall_in(paths, fresh_snapshot(paths, now, settings), now, settings)


def _folder_name(folder: str) -> str:
    return folder.rstrip("/").rpartition("/")[2] or "unknown folder"


def builds_text(stall: HeadStall) -> str:
    lines = [f"The build queue head has waited {stall.waited / 60:.0f} min. No step started for {stall.quiet / 60:.0f} min.",
             f"Head: {stall.step} in {_folder_name(stall.folder)} (pid {stall.pid}) needs {gib(stall.need)}."]
    if isinstance(stall.build_space, records.BuildSpaceHold):
        lines.append(records.build_space_text(stall.build_space) + ".")
        return "\n".join(lines)
    if stall.shortfall is not None:
        lines.extend(_shortfall_lines(stall.need, stall.shortfall))
        return "\n".join(lines)
    if stall.agents is not None:
        lines.append(f"natedev memory is held outside the build queue: {gib(stall.agents)} in agent sessions.")
        lines.append("The head starts when the agent sessions free memory.")
        return "\n".join(lines)
    scan = stall.compiler_scan
    if isinstance(scan, UnreadableCompilers):
        compilers = "compiler" if scan.count == 1 else "compilers"
        lines.append(f"sccache: {scan.count} {compilers} not readable; uses can be low")
    elif isinstance(scan, CompilerScanCountUnavailable):
        lines.append("sccache: compiler scan incomplete; uses can be low")
    lines.append("Holders:")
    for holder in stall.holders:
        used = gib(holder.used) if isinstance(holder.used, int) else "unknown"
        pid = f"pid {holder.pid}" if isinstance(holder.pid, int) else "pid unknown"
        duration = f"{holder.held_for / 60:.0f} min" if isinstance(holder.held_for, float) else "unknown"
        lines.append(f"- {holder.step} in {_folder_name(holder.folder)} ({pid}): "
                     + f"promise {gib(holder.promise)}, uses {used}, held for {duration}")
    lines.append("The head starts only when a holder ends. Check each holder that uses much less than its promise.")
    return "\n".join(lines)


def _shortfall_lines(need: int, shortfall: OutsideShortfall) -> list[str]:
    lines = [f"The head cannot start with zero build use: natedev then has {gib(max(0, shortfall.room))} of room, "
             + f"{gib(need - shortfall.room)} short."]
    if shortfall.agents is not None:
        lines.append(f"Agent sessions hold {gib(shortfall.agents)}, working set plus swap.")
    if shortfall.largest:
        lines.append("Largest agent sessions:")
        lines.extend(f"- {scope.program} (pid {scope.pid}): {gib(scope.bytes)}" for scope in shortfall.largest)
    lines.append("No queue event ends this wait. The head starts only when memory outside the build queue is freed.")
    lines.extend(ACT_NOW)
    return lines


def space_alert_text(hold: SpaceHold) -> str:
    steps = "1 local step waits" if hold.waiting == 1 else f"{hold.waiting} local steps wait"
    return (f"/build has {hold.free_gib} GiB free, below the {hold.floor_gib} GiB floor. {steps}; "
            f"no local step starts until /build is at the floor. "
            f"Head: {hold.step} in {_folder_name(hold.folder)} needs {gib(hold.need)}.")


def space_clear_text(floor_gib: int) -> str:
    return f"/build is at or above the {floor_gib} GiB floor again; local steps can start."


def _run(command: list[str], text: str = "") -> bool:
    from scripts.message import send_budget, send_result
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=send_budget.seconds(), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"head-stall watch: send failed: {error}", file=sys.stderr)
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        if outcome.header.copy_waits or outcome.header.outcome in {"sent", "skipped", "queued", "kept"}:
            return True
        print(f"head-stall watch: {outcome.header.outcome}: {outcome.header.detail}", file=sys.stderr)
    else:
        print(f"head-stall watch: send result unconfirmed: {result.stderr.strip() or result.returncode}", file=sys.stderr)
    return False


def _state_record(state: Path) -> dict[str, object]:
    try:
        raw = cast(object, json.loads(state.read_text()))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def send_alert(stall: HeadStall, state: Path, now: float, run: Callable[[list[str], str], bool]) -> None:
    """Record the accepted alert for this stall."""
    if not switch.allowed(STALL_ALERT):
        return
    record = _state_record(state)
    delivered = _recipient_times(record.get("alerted"))
    previous = delivered.get(ALERT_DUTY)
    if previous is not None and stall.last_start <= previous:
        return
    if _send_alert(f"head-stall-{stall.last_start}", builds_text(stall), run):
        record.update(alerted={ALERT_DUTY.value: stall.last_start}, at=now)
        write_text_atomic(state, json.dumps(record) + "\n")


def _send_alert(key: str, text: str, run: Callable[[list[str], str], bool]) -> bool:
    from scripts.message.session_send import session_send_argv

    try:
        recipient = duty_alert.recipient(ALERT_DUTY)
    except (OSError, ValueError) as error:
        print(f"head-stall watch: cannot route the alert: {error}", file=sys.stderr)
        return False
    command = session_send_argv(recipient.address, sender=SENDER, urgent=False)
    command.extend(["--key", key])
    return run(command, recipient.message(text))


def _recipient_times(value: object) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    times = cast(dict[str, object], value)
    return {recipient: float(time) for recipient, time in times.items()
            if isinstance(time, (int, float)) and not isinstance(time, bool)}


def read_space_alert(record: dict[str, object]) -> SpaceAlert | NoSpaceAlert:
    saved = record.get("space_alert")
    if not isinstance(saved, dict):
        return NoSpaceAlert()
    fields = cast(dict[str, object], saved)
    since, floor_gib = fields.get("since"), fields.get("floor_gib")
    if not isinstance(since, (int, float)) or isinstance(since, bool) or type(floor_gib) is not int:
        return NoSpaceAlert()
    return SpaceAlert(float(since), floor_gib, _recipient_times(fields.get("alerted")),
                      _recipient_times(fields.get("cleared")))


def _write_space_alert(state: Path, record: dict[str, object], saved: SpaceAlert | NoSpaceAlert) -> None:
    match saved:
        case SpaceAlert(since, floor_gib, alerted, cleared):
            record["space_alert"] = {"since": since, "floor_gib": floor_gib, "alerted": alerted, "cleared": cleared}
        case NoSpaceAlert():
            _ = record.pop("space_alert", None)
    write_text_atomic(state, json.dumps(record) + "\n")


def watch_space(hold: SpaceHold | NoSpaceHold, state: Path, now: float,
                run: Callable[[list[str], str], bool]) -> None:
    """Send one alert when a low space period begins and one line when it ends."""
    record = _state_record(state)
    before = read_space_alert(record)
    if isinstance(hold, SpaceHold):
        # A clear line already sent ends that period, so a new hold starts a new one.
        if isinstance(before, SpaceAlert) and not before.cleared:
            saved = before
        else:
            saved = SpaceAlert(now, hold.floor_gib, {}, {})
            _write_space_alert(state, record, saved)
        if ALERT_DUTY in saved.alerted or not switch.allowed(SPACE_LOW_ALERT):
            return
        if _send_alert(f"build-space-low-{saved.since}", space_alert_text(hold), run):
            saved.alerted[ALERT_DUTY.value] = now
            _write_space_alert(state, record, saved)
    elif isinstance(before, SpaceAlert):
        # Legacy records can have receipts for the previous recipients.
        if (not before.alerted or set(before.cleared) >= set(before.alerted)
                or not switch.allowed(SPACE_CLEAR_ALERT)
                or _send_alert(f"build-space-clear-{before.since}", space_clear_text(before.floor_gib), run)):
            _write_space_alert(state, record, NoSpaceAlert())


def watch_once(paths: StallPaths, now: float, run: Callable[[list[str], str], bool] = _run) -> HeadStall | NoStall:
    """Alert once for each stall. A new step start permits another alert.

    A stale snapshot neither starts nor ends a low space period.
    """
    settings = conf.read("build_admission")
    snapshot = fresh_snapshot(paths, now, settings)
    stall = stall_in(paths, snapshot, now, settings)
    errors: list[OSError] = []
    if isinstance(stall, HeadStall):
        try:
            send_alert(stall, paths.state, now, run)
        except OSError as error:
            errors.append(error)
    if snapshot is not None:
        try:
            watch_space(find_space_hold(snapshot), paths.state, now, run)
        except OSError as error:
            errors.append(error)
    if errors:
        raise errors[0]
    return stall
