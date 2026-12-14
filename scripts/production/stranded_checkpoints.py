#!/usr/bin/env python3
"""Store open checkpoints and read their merge evidence."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

from scripts.agents import remote
from scripts.direct import plan_history
from scripts.lib import file_lock, git_files, machines, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.production import land_queue, land_runs, staff, waits_on
from scripts.production.stall_watch_config import finite_timestamp, stall_watch_state_dir


HASH = re.compile(r"[0-9a-f]{7,64}")
RECORD_BYTES = 64 * 1024
MERGE_BYTES = 16 * 1024 * 1024
READ_CHUNK = 64 * 1024
GIT_SECONDS = 10.0


class CheckpointKey(NamedTuple):
    unit: str
    phase: str
    commit: str

    @property
    def notice_key(self) -> str:
        words = json.dumps((self.unit, self.phase, self.commit.lower()), ensure_ascii=True)
        return "stall-watch:checkpoint:" + hashlib.sha256(words.encode()).hexdigest()


class ReportedCheckpoint(NamedTuple):
    time: float


class UnreportedCheckpoint(NamedTuple):
    """The sender has no confirmed acceptance for this record."""


class OpenCheckpoint(NamedTuple):
    unit: str
    unit_id: staff.StaffId
    parent: staff.StaffId
    phase: str
    commit: str
    checkpoint_time: float
    repository: Path
    report: ReportedCheckpoint | UnreportedCheckpoint = UnreportedCheckpoint()
    repository_host: str = ""
    event_id: str = ""

    @property
    def key(self) -> CheckpointKey:
        return CheckpointKey(self.unit, self.phase, self.commit)


class EvidenceUnavailable(NamedTuple):
    reason: str


class CheckpointAbsent(NamedTuple):
    """The store has no record for this unit and phase."""


class OpenCheckpoints(NamedTuple):
    records: tuple[OpenCheckpoint, ...]
    problems: tuple[str, ...]


def store_dir(state_dir: Path) -> Path:
    return state_dir / "checkpoints"


def checkpoint_path(state_dir: Path, unit_id: staff.StaffId, phase: str) -> Path:
    words = json.dumps((unit_id, phase), ensure_ascii=True)
    return store_dir(state_dir) / "open" / (hashlib.sha256(words.encode()).hexdigest() + ".json")


def fields(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError("expected an object")
    return cast(dict[str, object], raw)


def time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("checkpoint evidence deadline expired")
    return left


def read_text(path: Path, *, limit: int = RECORD_BYTES) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"{path}: expected a regular file")
        if metadata.st_size > limit:
            raise ValueError(f"{path}: exceeds the read limit")
        data = bytearray()
        while True:
            chunk = os.read(descriptor, min(READ_CHUNK, limit + 1 - len(data)))
            if not chunk:
                return data.decode("utf-8")
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError(f"{path}: exceeds the read limit")
    finally:
        os.close(descriptor)


def string(row: dict[str, object], key: str) -> str:
    value = row[key]
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1:
        raise ValueError(f"expected one line in {key}")
    return value


def commits(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError("expected a list of commits")
    hashes: list[str] = []
    for commit in cast(list[object], raw):
        if not isinstance(commit, str) or not HASH.fullmatch(commit.lower()):
            raise ValueError("invalid commit hash")
        hashes.append(commit.lower())
    return tuple(hashes)


def checkpoint_timestamp(raw: object) -> float:
    timestamp = finite_timestamp(raw)
    _ = datetime.fromtimestamp(timestamp, UTC)
    return timestamp


def decode_record(row: dict[str, object]) -> OpenCheckpoint:
    repository = Path(string(row, "repository"))
    commit = string(row, "commit").lower()
    if not repository.is_absolute() or len(commit) not in (40, 64) or not HASH.fullmatch(commit):
        raise ValueError("expected an absolute repository path and a full commit hash")
    report = (ReportedCheckpoint(checkpoint_timestamp(row["reported_time"])) if "reported_time" in row
              else UnreportedCheckpoint())
    host = string(row, "repository_host") if "repository_host" in row else ""
    return OpenCheckpoint(string(row, "unit"), staff.StaffId(string(row, "unit_id")),
                          staff.StaffId(string(row, "parent")), string(row, "phase"), commit,
                          checkpoint_timestamp(row["checkpoint_time"]), repository, report, host,
                          string(row, "event_id") if "event_id" in row else "")


def encode_record(record: OpenCheckpoint) -> dict[str, object]:
    row: dict[str, object] = {**record._asdict(), "repository": str(record.repository)}
    del row["report"]
    if not record.repository_host:
        del row["repository_host"]
    if not record.event_id:
        del row["event_id"]
    if isinstance(record.report, ReportedCheckpoint):
        row["reported_time"] = record.report.time
    return row


class SlotEvent(NamedTuple):
    time: float
    id: str


class VoidedCheckpoint(NamedTuple):
    commit: str
    time: float
    event_id: str

    def matches(self, checkpoint: OpenCheckpoint) -> bool:
        return ((self.commit, self.time) == (checkpoint.commit, checkpoint.checkpoint_time)
                and (not self.event_id or not checkpoint.event_id or self.event_id == checkpoint.event_id))


class CheckpointSlot(NamedTuple):
    event: SlotEvent
    record: OpenCheckpoint | CheckpointAbsent
    seeded: bool = False
    voided: VoidedCheckpoint | None = None


def read_slot(path: Path) -> CheckpointSlot | CheckpointAbsent | EvidenceUnavailable:
    try:
        row = fields(cast(object, json.loads(read_text(path))))
        if "slot_event" not in row:
            record = decode_record(row)
            return CheckpointSlot(SlotEvent(record.checkpoint_time, record.event_id), record)
        stamp = fields(row["slot_event"])
        event = SlotEvent(checkpoint_timestamp(stamp["time"]), string(stamp, "id"))
        voided = None
        if "voided" in row:
            target = fields(row["voided"])
            target_id = target.get("event_id", "")
            if not isinstance(target_id, str):
                raise ValueError("invalid voided event ID")
            voided = VoidedCheckpoint(string(target, "commit"), checkpoint_timestamp(target["time"]), target_id)
        return CheckpointSlot(event, decode_record(row) if "commit" in row else CheckpointAbsent(),
                              row.get("seeded") is True, voided)
    except FileNotFoundError:
        return CheckpointAbsent()
    except (OSError, ValueError, KeyError, OverflowError, RecursionError) as error:
        return EvidenceUnavailable(f"{path}: {error}")


def read_checkpoint(path: Path) -> OpenCheckpoint | CheckpointAbsent | EvidenceUnavailable:
    slot = read_slot(path)
    return slot.record if isinstance(slot, CheckpointSlot) else slot


def open_checkpoints(state_dir: Path) -> OpenCheckpoints:
    folder = store_dir(state_dir) / "open"
    try:
        paths = sorted(path for path in folder.iterdir() if path.suffix == ".json" and not path.name.startswith("."))
    except FileNotFoundError:
        return OpenCheckpoints((), ())
    except OSError as error:
        return OpenCheckpoints((), (f"{folder}: {error}",))
    records: list[OpenCheckpoint] = []
    problems: list[str] = []
    for path in paths:
        read = read_checkpoint(path)
        if isinstance(read, EvidenceUnavailable):
            problems.append(read.reason)
        elif isinstance(read, OpenCheckpoint):
            if path != checkpoint_path(state_dir, read.unit_id, read.phase):
                problems.append(f"{path}: record identity does not match its path")
            else:
                records.append(read)
    return OpenCheckpoints(tuple(records), tuple(problems))


def publish(path: Path, event: SlotEvent, record: OpenCheckpoint | CheckpointAbsent, *, seeded: bool = False,
            voided: VoidedCheckpoint | None = None) -> None:
    row = encode_record(record) if isinstance(record, OpenCheckpoint) else {}
    if event.id:
        row["slot_event"] = event._asdict()
    if seeded:
        row["seeded"] = True
    if voided is not None:
        row["voided"] = voided._asdict()
    write_text_atomic(path, json.dumps(row, allow_nan=False) + "\n")


def replace_checkpoint(path: Path, expected: OpenCheckpoint, replacement: OpenCheckpoint | CheckpointAbsent, *,
                       wait: bool = True) -> bool:
    """Change the slot only if it still contains the observed record."""
    with file_lock.exclusive(path.parent.parent / "write.lock", wait=wait) as locked:
        if locked is file_lock.LockResult.BUSY:
            raise OSError(f"{path}: checkpoint record is busy")
        current = read_slot(path)
        if isinstance(current, EvidenceUnavailable):
            raise ValueError(current.reason)
        if not isinstance(current, CheckpointSlot) or current.record != expected:
            return False
        event = current.event
        if not event.id:
            event = SlotEvent(event.time, f"checkpoint:{expected.commit}")
        publish(path, event, replacement, seeded=current.seeded, voided=current.voided)
        return True


class MergeEvidence(NamedTuple):
    queued: tuple[str, ...]
    running: tuple[str, ...]
    landed: tuple[str, ...]


class CheckpointLanded(NamedTuple):
    """The commit is on main or has a successful merge result."""


class CheckpointInMerge(NamedTuple):
    """A running merge or a queued row names the commit."""


class CheckpointOutsideMerge(NamedTuple):
    """The commit is outside main and the merge line."""


def lands() -> MergeEvidence | EvidenceUnavailable:
    """Read each land input strictly. Keep all records in place."""
    source = land_queue.line_path()
    try:
        line = cast(object, json.loads(read_text(source, limit=MERGE_BYTES)))
        if not isinstance(line, list):
            raise ValueError("expected a list of merge rows")
        queued: list[str] = []
        for item in cast(list[object], line):
            row = fields(item)
            _ = string(row, "label")
            _ = datetime.fromisoformat(string(row, "added"))
            hashes = commits(row["commits"])
            queued.extend(hashes)
            batch = row["batch"]
            if not isinstance(batch, str):
                raise ValueError("invalid merge batch path")
            if not hashes and not batch:
                raise ValueError("merge row has no commits or batch")
            if batch:
                source = Path(batch)
                contents = read_text(source, limit=MERGE_BYTES)
                entries = land_queue._parse_batch_entries(contents.splitlines(), require_all=True)  # pyright: ignore[reportPrivateUsage]
                if not entries:
                    raise ValueError("merge batch is unreadable or empty")
                queued.extend(entry.row.commit.lower() for entry in entries)
                source = land_queue.line_path()

        source = land_runs.lands_dir()
        try:
            paths = tuple(source.iterdir())
        except FileNotFoundError:
            paths = ()
        running: list[str] = []
        for path in paths:
            if path.suffix != ".json" or path.name.startswith("."):
                continue
            source = path
            try:
                row = fields(cast(object, json.loads(read_text(path))))
            except FileNotFoundError:
                continue
            pid = row["pid"]
            if type(pid) is not int or pid < 1 or path.stem != str(pid):
                raise ValueError("invalid running merge PID")
            started = string(row, "start")
            hashes = commits(row["commits"])
            owners = row.get("owners", [])
            if (not isinstance(owners, list) or not all(isinstance(owner, str) for owner in cast(list[object], owners))
                    or not isinstance(row.get("group_id", ""), str)):
                raise ValueError("invalid running merge owners or group")
            owner = process_start(pid)
            if isinstance(owner, Unreadable):
                return EvidenceUnavailable(f"{source}: {owner.reason}")
            if isinstance(owner, Started) and owner.start == started:
                running.extend(hashes)

        source = land_runs.results_path()
        try:
            results = read_text(source, limit=MERGE_BYTES).splitlines()
        except FileNotFoundError:
            results = []
        landed: list[str] = []
        for number, text in enumerate(results, 1):
            try:
                row = fields(cast(object, json.loads(text)))
                (commit,) = commits([row["commit"]])
                _ = datetime.fromisoformat(string(row, "time"))
                if (type(row["landed"]) is not bool
                        or not all(isinstance(row[key], str) for key in
                                   ("production", "unit", "phase", "step", "state", "detail"))
                        or not isinstance(row.get("group_id", ""), str)):
                    raise ValueError("invalid merge result")
                if row["landed"]:
                    landed.append(commit)
            except (ValueError, KeyError, RecursionError) as error:
                return EvidenceUnavailable(f"{source} line {number}: {error}")
        return MergeEvidence(tuple(queued), tuple(running), tuple(landed))
    except (OSError, ValueError, KeyError, RecursionError) as error:
        return EvidenceUnavailable(f"{source}: {error}")


def checkpoint_git(record: OpenCheckpoint, args: list[str], deadline: float, *, input_text: str = ""
                   ) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(record.repository), *args]
    if record.repository_host and record.repository_host != staff.OWNER_MACHINE:
        host = machines.machine_alias(record.repository_host)
        if isinstance(host, machines.MachineNameRefused):
            raise ValueError(host.reason)
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host.alias, shlex.join(command)]
    return subprocess.run(command, input=input_text, capture_output=True, text=True, check=False,
                          timeout=min(time_left(deadline), GIT_SECONDS))


def checkpoint_state(record: OpenCheckpoint, evidence: MergeEvidence, *, deadline: float = math.inf) -> (
        CheckpointLanded | CheckpointInMerge | CheckpointOutsideMerge | EvidenceUnavailable):
    """Check the checkpoint against main and the commits in the merge line."""
    if land_runs.holds(evidence.landed, record.commit):
        return CheckpointLanded()
    try:
        main = checkpoint_git(record, ["merge-base", "--is-ancestor", record.commit, "origin/main"], deadline)
        if main.returncode == 0:
            return CheckpointLanded()
        if main.returncode != 1:
            raise ValueError(main.stderr.strip() or f"Git exit {main.returncode}")
        listed = tuple(dict.fromkeys((*evidence.running, *evidence.queued)))
        if land_runs.holds(listed, record.commit):
            return CheckpointInMerge()
        carried = waits_on.read_carried(listed, lambda args, tips: checkpoint_git(record, args, deadline, input_text=tips))
        if isinstance(carried, waits_on.CarryUnavailable):
            return EvidenceUnavailable(f"{record.repository}: {carried.reason}")
        if land_runs.holds(carried, record.commit):
            return CheckpointInMerge()
        return CheckpointOutsideMerge()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return EvidenceUnavailable(f"{record.repository}: {error}")


def previous_sightings(path: Path, tick: int) -> dict[str, float]:
    """Take the previous tick's sightings. A failed tick clears the sequence."""
    try:
        text = read_text(path, limit=MERGE_BYTES)
    except FileNotFoundError:
        return {}
    path.unlink()
    state = fields(cast(object, json.loads(text)))
    if state["tick"] != tick - 1:
        return {}
    return {key: finite_timestamp(value) for key, value in fields(state["first_seen"]).items()}


def can_seed(slot: CheckpointSlot | CheckpointAbsent, event: SlotEvent,
             record: OpenCheckpoint | CheckpointAbsent) -> bool:
    if isinstance(slot, CheckpointAbsent):
        return True
    current = slot.record
    if isinstance(current, OpenCheckpoint) and not slot.seeded:
        return False
    if slot.voided is not None and isinstance(record, OpenCheckpoint):
        if slot.voided.matches(record):
            return False
        if event <= slot.event:
            return isinstance(current, CheckpointAbsent) or event.time > current.checkpoint_time
    return event > slot.event


def apply_change(state_dir: Path, change: dict[str, object]) -> bool:
    """Apply a history event once. Keep its order when it closes the slot."""
    action = string(change, "action")
    if action in ("save", "seed"):
        record = decode_record(fields(change["record"]))
        unit_id, phase = record.unit_id, record.phase
    elif action in ("drop", "seed-drop", "void"):
        record = CheckpointAbsent()
        unit_id, phase = staff.StaffId(string(change, "unit_id")), string(change, "phase")
    else:
        raise ValueError(f"unknown checkpoint action {action}")
    event = SlotEvent(checkpoint_timestamp(change["event_time"]), string(change, "event_id"))
    if isinstance(record, OpenCheckpoint) and (
            record.checkpoint_time != event.time or record.event_id and record.event_id != event.id):
        raise ValueError("the checkpoint does not match the save event")
    path = checkpoint_path(state_dir, unit_id, phase)
    seeded = action in ("seed", "seed-drop")
    if seeded:
        observed = read_slot(path)
        if isinstance(observed, EvidenceUnavailable):
            raise ValueError(observed.reason)
        if not can_seed(observed, event, record):
            return False
    if action == "seed" and isinstance(record, OpenCheckpoint):
        evidence = lands()
        if isinstance(evidence, EvidenceUnavailable):
            raise ValueError(evidence.reason)
        result = checkpoint_state(record, evidence)
        if isinstance(result, EvidenceUnavailable):
            raise ValueError(result.reason)
    else:
        result = CheckpointOutsideMerge()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(store_dir(state_dir) / "write.lock"):
        slot = read_slot(path)
        if isinstance(slot, EvidenceUnavailable):
            raise ValueError(slot.reason)
        if isinstance(slot, CheckpointSlot) and event.id == slot.event.id:
            return False
        if seeded and not can_seed(slot, event, record):
            return False
        if not seeded and isinstance(slot, CheckpointSlot) and event <= slot.event:
            return False
        voided = None
        if action == "void":
            if not isinstance(slot, CheckpointSlot) or not isinstance(slot.record, OpenCheckpoint):
                return False
            target_id = change.get("voided_event_id", "")
            if not isinstance(target_id, str):
                raise ValueError("invalid voided event ID")
            voided = VoidedCheckpoint(string(change, "commit").lower(), checkpoint_timestamp(change["time"]), target_id)
            if not voided.matches(slot.record):
                return False
        if seeded and isinstance(slot, CheckpointSlot) and event < slot.event:
            if not isinstance(result, CheckpointOutsideMerge):
                return False
            event, voided = slot.event, slot.voided
        if not isinstance(result, CheckpointOutsideMerge):
            record = CheckpointAbsent()
        publish(path, event, record, seeded=seeded, voided=voided)
        return not seeded or isinstance(record, OpenCheckpoint)


def save_checkpoint(state_dir: Path, record: OpenCheckpoint, *, seed: bool = False) -> bool:
    return apply_change(state_dir, {"action": "seed" if seed else "save", "record": encode_record(record),
                                    "event_id": record.event_id or f"checkpoint:{record.commit}:{record.checkpoint_time}",
                                    "event_time": record.checkpoint_time})


def contact_peer(host: str, command: str, body: str = "", *, timeout: float = 10) -> str:
    remote = "~/.claude/scripts/lib/py ~/.claude/scripts/production/stranded_checkpoints.py " + command
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, remote],
                                input=body, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"{host}: checkpoint request timed out") from error
    if result.returncode:
        raise OSError(" ".join(result.stderr.split()) or f"{host}: exit {result.returncode}")
    return result.stdout


def contact_store(command: str, body: str = "") -> str:
    return contact_peer(staff.OWNER_MACHINE, command, body)


def record_change(change: dict[str, object], *, state_dir: Path | None = None) -> bool:
    if staff.is_owner():
        return apply_change(state_dir if state_dir is not None else stall_watch_state_dir(), change)
    return contact_store("apply", json.dumps(change, allow_nan=False)).strip() == "applied"


def board_checkpoints() -> OpenCheckpoints:
    if staff.is_owner():
        return open_checkpoints(stall_watch_state_dir())
    try:
        payload = fields(cast(object, json.loads(contact_store("show"))))
        rows, problems = payload["records"], payload["problems"]
        if not isinstance(rows, list) or not isinstance(problems, list):
            raise ValueError("invalid checkpoint store response")
        return OpenCheckpoints(tuple(decode_record(fields(row)) for row in cast(list[object], rows)),
                               tuple(str(problem) for problem in cast(list[object], problems)))
    except (OSError, ValueError, KeyError, OverflowError, RecursionError) as error:
        return OpenCheckpoints((), (str(error),))


def from_event(owner: staff.StaffRow, parent: staff.StaffId, event: dict[str, object]) -> OpenCheckpoint:
    """Resolve a checkpoint source, including events from before the store."""
    recorded = event.get("checkpoint_repository")
    if isinstance(recorded, str) and Path(recorded).is_absolute():
        repository = Path(recorded)
    else:
        recorded = event.get("working_dir")
        folder = Path(recorded) if isinstance(recorded, str) and recorded else Path(".")
        try:
            if not folder.is_absolute():
                raise ValueError("checkpoint worktree is unavailable")
            repository = git_files.locate(folder).common_dir
        except (OSError, ValueError, RuntimeError):
            if (not isinstance(owner.worktree, staff.PresentWorktree)
                    or not staff.is_owner() and staff.worktree_host(owner.worktree.machine) !=
                    staff.worktree_host(remote.local_machine())):
                raise ValueError(f"{owner.name}: checkpoint repository is unavailable") from None
            repository = git_files.locate(owner.worktree.path).common_dir
    row = {"unit": owner.name, "unit_id": owner.id, "parent": parent, "phase": event.get("phase_id"),
           "commit": event.get("checkpoint_commit"), "checkpoint_time": event.get("timestamp_epoch"),
           "repository": str(repository)}
    event_id = event.get("event_id")
    if isinstance(event_id, str) and event_id:
        row["event_id"] = event_id
    host = event.get("checkpoint_repository_host")
    if isinstance(host, str) and host:
        row["repository_host"] = host
    elif not staff.is_owner():
        row["repository_host"] = remote.local_machine()
    return decode_record(row)


type HistorySlot = tuple[staff.StaffId, str]


class HistoryCandidates(NamedTuple):
    events: dict[HistorySlot, dict[str, object]]
    problems: dict[HistorySlot, str]
    unreadable: tuple[str, ...]


def history_stamp(event: dict[str, object]) -> SlotEvent:
    at = checkpoint_timestamp(event["timestamp_epoch"])
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        event_id = f'{event.get("event_type")}:{event.get("checkpoint_commit", "")}:{at}'
    return SlotEvent(at, event_id)


def history_candidates(owners: frozenset[staff.StaffId]) -> HistoryCandidates:
    """Find the last checkpoint or drop for each slot in local run histories."""
    candidates: dict[HistorySlot, dict[str, object]] = {}
    problems: dict[HistorySlot, str] = {}
    unreadable: list[str] = []
    affected: dict[staff.StaffId, str] = {}
    try:
        paths = sorted((plan_history.history_root() / "runs").iterdir())
    except FileNotFoundError:
        paths = []
    except OSError as error:
        return HistoryCandidates({}, {}, (str(error),))
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        try:
            start = plan_history.run_started_event(path) if path.is_file() else None
        except (OSError, RecursionError):
            start = None
        if start is None:
            unreadable.append(f"{path}: run header is unreadable")
            continue
        owner_id = start.get(unit_runs.OWNER_FIELD)
        if not isinstance(owner_id, str) or (owner := staff.StaffId(owner_id)) not in owners:
            continue
        history = plan_history.read_run_history(path)
        if isinstance(history, plan_history.IncompleteRunHistory):
            reason = f"{path}: run history is incomplete"
            phases = {phase for event in history.events if isinstance(phase := event.get("phase_id"), str) and phase}
            if phases:
                problems.update(((owner, phase), reason) for phase in phases)
            else:
                affected[owner] = reason
            continue
        working_dirs: dict[str, str] = {}
        for event in history.events:
            instance = event.get("phase_instance_id")
            if event.get("event_type") == "phase_started" and isinstance(instance, str):
                working_dirs[instance] = str(event.get("working_dir") or start.get("working_dir") or "")
            if event.get("event_type") not in ("checkpoint", "phase_dropped"):
                continue
            phase = event.get("phase_id")
            if not isinstance(phase, str) or not phase:
                affected[owner] = f"{path}: history event has no phase"
                continue
            slot = owner, phase
            try:
                if slot in candidates and history_stamp(event) < history_stamp(candidates[slot]):
                    continue
                _ = history_stamp(event)
            except (ValueError, KeyError, OverflowError) as error:
                problems[slot] = f"{path}: {error}"
                continue
            working_dir = working_dirs.get(instance, "") if isinstance(instance, str) else ""
            candidates[slot] = {**event, "working_dir": event.get("working_dir") or working_dir or start.get("working_dir")}
    for owner, reason in affected.items():
        phases = [phase for unit_id, phase in candidates if unit_id == owner]
        if phases:
            problems.update(((owner, phase), reason) for phase in phases)
        else:
            unreadable.append(f"{owner}: {reason}")
    return HistoryCandidates(candidates, problems, tuple(unreadable))


def seed(state_dir: Path, snapshot: staff.StaffSnapshot) -> int:
    owners = {row.id: row for row in staff.active(snapshot, "unit") if isinstance(row.parent, staff.ReportsTo)}
    history = history_candidates(frozenset(owners))
    count = 0
    failed = bool(history.problems or history.unreadable)
    for (unit_id, phase), reason in sorted(history.problems.items()):
        print(f"checkpoint seed: {owners[unit_id].name} phase {phase}: {reason}", file=sys.stderr)
    for reason in history.unreadable:
        print(f"checkpoint seed: {reason}", file=sys.stderr)
    for (unit_id, phase), event in sorted(history.events.items()):
        if (unit_id, phase) in history.problems:
            continue
        owner = owners[unit_id]
        assert isinstance(owner.parent, staff.ReportsTo)
        try:
            stamp = history_stamp(event)
            change: dict[str, object] = {"event_id": stamp.id, "event_time": stamp.time}
            if event["event_type"] == "checkpoint":
                checkpoint = from_event(owner, owner.parent.id, event)
                change.update(action="seed", record=encode_record(checkpoint))
            else:
                change.update(action="seed-drop", unit_id=unit_id, phase=phase)
            if record_change(change, state_dir=state_dir):
                print(f"{owner.name} phase {phase}: {event['checkpoint_commit']}")
                count += 1
        except (OSError, ValueError, KeyError, OverflowError, RuntimeError) as error:
            print(f"checkpoint seed: {owner.name} phase {phase}: {error}", file=sys.stderr)
            failed = True
    print(f"Seeded {count} checkpoint records.")
    return int(failed)


def notice_receipt(key: str) -> bool:
    """Read the send key for a delivery or durable queue entry."""
    from scripts.message import review_hold
    from scripts.message.send_result import HandoffWait

    directory = review_hold.message_state_directory()
    keys = fields(review_hold.read_message_keys(directory, require_readable=True))
    state = fields(keys.get(key, {}))
    if state.get("once_confirmed") is True:
        return True
    last = fields(state.get("last", {}))
    handoffs = fields(state.get("handoffs", {}))
    pending = fields(state.get("pending", {}))
    pause = fields(state.get("pause_acceptance", {}))
    for recipient, at in last.items():
        if not isinstance(at, str) or recipient in pending or pause.get(recipient) == at:
            continue
        handoff = fields(handoffs.get(recipient, {}))
        if handoff.get("accepted_at") != at or handoff.get("wait") == HandoffWait.QUEUED:
            return True
    if state.get("once_accepted") is True:
        from scripts.message import send

        # Send can recover a queue entry before it saves the recipient handoff.
        for path in (directory / "queue").glob("*.jsonl"):
            try:
                entries = send.read_queue(path)
            except (OSError, UnicodeError):
                continue
            if any(entry["key"] == key and send.queued_once(entry) for entry in entries):
                return True
    return False


def main() -> int:
    try:
        state_dir = stall_watch_state_dir()
        match sys.argv[1:]:
            case ["seed"]:
                return seed(state_dir, staff.snapshot())
            case ["receipt"]:
                request = fields(cast(object, json.load(sys.stdin)))
                print(json.dumps(notice_receipt(string(request, "key"))))
                return 0
            case ["show" | "apply" as command]:
                if not staff.is_owner():
                    raise ValueError(f"the checkpoint store is on {staff.OWNER_MACHINE}")
                if command == "apply":
                    if apply_change(state_dir, fields(cast(object, json.load(sys.stdin)))):
                        print("applied")
                else:
                    store = open_checkpoints(state_dir)
                    print(json.dumps({"records": [encode_record(row) for row in store.records], "problems": store.problems}))
                return 0
            case _:
                pass
        print("Usage: stranded_checkpoints.py seed", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, OverflowError, RecursionError, RuntimeError) as error:
        print(f"checkpoint store: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
