"""Store the open checkpoint for each unit and phase."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

from scripts.agents import remote
from scripts.lib import file_lock, git_files
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff
from scripts.production.stall_watch_config import finite_timestamp, stall_watch_state_dir


HASH = re.compile(r"[0-9a-f]{7,64}")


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
            if not outside_merge:
                return False
            event, voided = slot.event, slot.voided
        if not outside_merge:
            record = CheckpointAbsent()
        publish(path, event, record, seeded=seeded, voided=voided)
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
