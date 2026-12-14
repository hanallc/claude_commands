"""Store the open checkpoint for each unit and phase."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

from scripts.agents import remote
from scripts.lib import file_lock, git_files, machines
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff
from scripts.production.stall_watch_config import finite_timestamp, stall_watch_state_dir


HASH = re.compile(r"[0-9a-f]{7,64}")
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


def read_text(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{path}: expected a regular file")
        with open(descriptor, encoding="utf-8", newline="", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


def string(row: dict[str, object], key: str) -> str:
    value = row[key]
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1:
        raise ValueError(f"expected one line in {key}")
    return value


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
    retained: tuple[OpenCheckpoint, ...] = ()

    @property
    def records(self) -> tuple[OpenCheckpoint, ...]:
        return ((self.record,) if isinstance(self.record, OpenCheckpoint) else ()) + self.retained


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
        retained = row.get("retained", [])
        if not isinstance(retained, list):
            raise ValueError("expected a list of retained checkpoints")
        return CheckpointSlot(event, decode_record(row) if "commit" in row else CheckpointAbsent(),
                              row.get("seeded") is True, voided,
                              tuple(decode_record(fields(item)) for item in cast(list[object], retained)))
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
        read = read_slot(path)
        if isinstance(read, EvidenceUnavailable):
            problems.append(read.reason)
        elif isinstance(read, CheckpointSlot):
            for record in read.records:
                if path != checkpoint_path(state_dir, record.unit_id, record.phase):
                    problems.append(f"{path}: record identity does not match its path")
                else:
                    records.append(record)
    return OpenCheckpoints(tuple(records), tuple(problems))


def publish(path: Path, event: SlotEvent, record: OpenCheckpoint | CheckpointAbsent, *, seeded: bool = False,
            voided: VoidedCheckpoint | None = None, retained: tuple[OpenCheckpoint, ...] = ()) -> None:
    row = encode_record(record) if isinstance(record, OpenCheckpoint) else {}
    if event.id:
        row["slot_event"] = event._asdict()
    if seeded:
        row["seeded"] = True
    if voided is not None:
        row["voided"] = voided._asdict()
    if retained:
        row["retained"] = [encode_record(item) for item in retained]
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
        if not isinstance(current, CheckpointSlot) or expected not in current.records:
            return False
        event = current.event
        if not event.id:
            event = SlotEvent(event.time, f"checkpoint:{expected.commit}")
        if current.record == expected:
            record, retained = replacement, current.retained
        else:
            record = current.record
            retained = tuple(item for old in current.retained
                             if isinstance(item := replacement if old == expected else old, OpenCheckpoint))
        publish(path, event, record, seeded=current.seeded, voided=current.voided, retained=retained)
        return True


def checkpoint_git(record: OpenCheckpoint, args: list[str], *, timeout: float, input_text: str = ""
                   ) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(record.repository), *args]
    if record.repository_host and record.repository_host != staff.OWNER_MACHINE:
        host = machines.machine_alias(record.repository_host)
        if isinstance(host, machines.MachineNameRefused):
            raise ValueError(host.reason)
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host.alias, shlex.join(command)]
    return subprocess.run(command, input=input_text, capture_output=True, text=True, check=False, timeout=timeout)


def contains_checkpoint(new: OpenCheckpoint, old: OpenCheckpoint, deadline: float) -> bool:
    if new.commit == old.commit:
        return True
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    try:
        result = checkpoint_git(new, ["merge-base", "--is-ancestor", old.commit, new.commit], timeout=remaining)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def can_seed(slot: CheckpointSlot | CheckpointAbsent, event: SlotEvent,
             record: OpenCheckpoint | CheckpointAbsent) -> bool:
    if isinstance(slot, CheckpointAbsent):
        return True
    current = slot.record
    if slot.records and not slot.seeded:
        return False
    if slot.voided is not None and isinstance(record, OpenCheckpoint):
        if slot.voided.matches(record):
            return False
        if event <= slot.event:
            return isinstance(current, CheckpointAbsent) or event.time > current.checkpoint_time
    return event > slot.event


def apply_change(state_dir: Path, change: dict[str, object], *,
                 seed_outside_merge: Callable[[OpenCheckpoint], bool] | None = None) -> bool:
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
        if seed_outside_merge is None:
            raise ValueError("checkpoint seed requires merge evidence")
        outside_merge = seed_outside_merge(record)
    else:
        outside_merge = True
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
        retained: tuple[OpenCheckpoint, ...] = ()
        if isinstance(slot, CheckpointSlot) and isinstance(record, OpenCheckpoint):
            deadline = time.monotonic() + GIT_SECONDS
            retained = tuple(old for old in slot.records if not contains_checkpoint(record, old, deadline))
        if action == "void":
            if not isinstance(slot, CheckpointSlot):
                return False
            target_id = change.get("voided_event_id", "")
            if not isinstance(target_id, str):
                raise ValueError("invalid voided event ID")
            voided = VoidedCheckpoint(string(change, "commit").lower(), checkpoint_timestamp(change["time"]), target_id)
            if not any(voided.matches(old) for old in slot.records):
                return False
            if isinstance(slot.record, OpenCheckpoint) and not voided.matches(slot.record):
                record = slot.record
            retained = tuple(old for old in slot.retained if not voided.matches(old))
        if seeded and isinstance(slot, CheckpointSlot) and event < slot.event:
            if not outside_merge:
                return False
            event, voided = slot.event, slot.voided
        if not outside_merge:
            record = CheckpointAbsent()
        publish(path, event, record, seeded=seeded, voided=voided, retained=retained)
        return not seeded or isinstance(record, OpenCheckpoint)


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


def record_change(change: dict[str, object], *, state_dir: Path | None = None,
                  seed_outside_merge: Callable[[OpenCheckpoint], bool] | None = None) -> bool:
    if staff.is_owner():
        return apply_change(state_dir if state_dir is not None else stall_watch_state_dir(), change,
                            seed_outside_merge=seed_outside_merge)
    return contact_store("apply", json.dumps(change, allow_nan=False)).strip() == "applied"


class PendingChange(NamedTuple):
    change: dict[str, object]
    unit_id: staff.StaffId
    unit: str
    phase: str
    event: SlotEvent
    checkpoint: OpenCheckpoint | None

    @property
    def notice_key(self) -> str:
        if self.checkpoint is not None:
            return self.checkpoint.key.notice_key
        words = json.dumps((self.unit_id, self.phase, self.event.id))
        return "stall-watch:checkpoint:pending:" + hashlib.sha256(words.encode()).hexdigest()


def pending_changes(state_dir: Path) -> tuple[PendingChange, ...]:
    try:
        rows = cast(object, json.loads(read_text(store_dir(state_dir) / "pending.json")))
    except FileNotFoundError:
        return ()
    if not isinstance(rows, list):
        raise ValueError("expected a list of pending checkpoint changes")
    pending: list[PendingChange] = []
    for item in cast(list[object], rows):
        row = fields(item)
        change = fields(row["change"])
        checkpoint = decode_record(fields(change["record"])) if change["action"] == "save" else None
        event = SlotEvent(checkpoint_timestamp(change["event_time"]), string(change, "event_id"))
        pending.append(PendingChange(change, staff.StaffId(string(row, "unit_id")), string(row, "unit"),
                                     string(row, "phase"), event, checkpoint))
    return tuple(sorted(pending, key=lambda item: item.event))


def write_pending(state_dir: Path, pending: tuple[PendingChange, ...]) -> None:
    rows = [dict(change=item.change, unit_id=item.unit_id, unit=item.unit, phase=item.phase) for item in pending]
    write_text_atomic(store_dir(state_dir) / "pending.json", json.dumps(rows, allow_nan=False) + "\n")


def queue_change(change: dict[str, object], member: staff.StaffRow, phase: str) -> None:
    _ = string({"phase": phase}, "phase")
    state_dir = stall_watch_state_dir()
    folder = store_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / "pending.lock"):
        pending = pending_changes(state_dir)
        event = SlotEvent(checkpoint_timestamp(change["event_time"]), string(change, "event_id"))
        if not any(item.event.id == event.id for item in pending):
            checkpoint = decode_record(fields(change["record"])) if change["action"] == "save" else None
            write_pending(state_dir, (*pending, PendingChange(change, member.id, member.name, phase, event, checkpoint)))


def drain_pending(state_dir: Path | None = None, *, deadline: float = math.inf, wait: bool = True) -> bool:
    """Deliver changes in order. Leave a failed change and all later changes in the file."""
    state_dir = stall_watch_state_dir() if state_dir is None else state_dir
    sent = False
    if not pending_changes(state_dir):
        return sent
    with file_lock.exclusive(store_dir(state_dir) / "pending.lock", wait=wait) as lock:
        if lock is file_lock.LockResult.BUSY:
            return sent
        pending = pending_changes(state_dir)
        for index, item in enumerate(pending):
            if time.monotonic() >= deadline:
                break
            sent = record_change(item.change, state_dir=state_dir) or sent
            write_pending(state_dir, pending[index + 1:])
    return sent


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


def history_stamp(event: dict[str, object]) -> SlotEvent:
    at = checkpoint_timestamp(event["timestamp_epoch"])
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        event_id = f'{event.get("event_type")}:{event.get("checkpoint_commit", "")}:{at}'
    return SlotEvent(at, event_id)
