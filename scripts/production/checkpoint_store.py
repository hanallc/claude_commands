"""Store the open checkpoint for each unit and phase."""

from __future__ import annotations

import fcntl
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


def read_text(path: Path, *, lock_history: bool = False) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{path}: expected a regular file")
        with open(descriptor, encoding="utf-8", newline="", closefd=False) as stream:
            if lock_history:
                fcntl.flock(descriptor, fcntl.LOCK_SH)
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


class CheckpointIdentity(NamedTuple):
    commit: str
    time: float
    event_id: str

    @classmethod
    def from_record(cls, record: OpenCheckpoint) -> CheckpointIdentity:
        return cls(record.commit, record.checkpoint_time, record.event_id)

    def matches(self, checkpoint: CheckpointIdentity) -> bool:
        return ((self.commit, self.time) == (checkpoint.commit, checkpoint.time)
                and (not self.event_id or not checkpoint.event_id or self.event_id == checkpoint.event_id))


class ClosedCheckpoint(NamedTuple):
    identity: CheckpointIdentity
    replacement: CheckpointIdentity | None = None
    voided: bool = False

    def encode(self) -> dict[str, object]:
        row: dict[str, object] = dict(self.identity._asdict())
        if self.replacement is not None:
            row["replacement"] = self.replacement._asdict()
        if self.voided:
            row["voided"] = True
        return row


class CheckpointSlot(NamedTuple):
    event: SlotEvent
    record: OpenCheckpoint | CheckpointAbsent
    seeded: bool = False
    retained: tuple[OpenCheckpoint, ...] = ()
    closed: tuple[ClosedCheckpoint, ...] = ()
    drop: SlotEvent | None = None

    @property
    def records(self) -> tuple[OpenCheckpoint, ...]:
        return ((self.record,) if isinstance(self.record, OpenCheckpoint) else ()) + self.retained


def read_slot(path: Path) -> CheckpointSlot | CheckpointAbsent | EvidenceUnavailable:
    try:
        row = fields(cast(object, json.loads(read_text(path))))
        if "slot_event" not in row:
            record = decode_record(row)
            return CheckpointSlot(SlotEvent(record.checkpoint_time, record.event_id), record)
        def stamp(raw: object) -> SlotEvent:
            value = fields(raw)
            return SlotEvent(checkpoint_timestamp(value["time"]), string(value, "id"))

        event = stamp(row["slot_event"])
        saved_closed = row.get("closed", [row["voided"]] if "voided" in row else [])
        if not isinstance(saved_closed, list):
            raise ValueError("expected a list of closed checkpoints")
        def identity(target: dict[str, object]) -> CheckpointIdentity:
            target_id = target.get("event_id", "")
            if not isinstance(target_id, str):
                raise ValueError("invalid closed event ID")
            return CheckpointIdentity(string(target, "commit"), checkpoint_timestamp(target["time"]), target_id)

        closed: list[ClosedCheckpoint] = []
        for item in cast(list[object], saved_closed):
            target = fields(item)
            replacement = identity(fields(target["replacement"])) if "replacement" in target else None
            closed.append(ClosedCheckpoint(identity(target), replacement, target.get("voided") is True or "voided" in row))
        retained = row.get("retained", [])
        if not isinstance(retained, list):
            raise ValueError("expected a list of retained checkpoints")
        drop = stamp(row["drop"]) if "drop" in row else None
        # An empty legacy recorder slot can record a phase drop.
        if "closed" not in row and not (closed or retained or "commit" in row or row.get("seeded") is True):
            drop = event
        return CheckpointSlot(event, decode_record(row) if "commit" in row else CheckpointAbsent(),
                              row.get("seeded") is True,
                              tuple(decode_record(fields(item)) for item in cast(list[object], retained)),
                              tuple(closed), drop)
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


def publish(path: Path, event: SlotEvent, record: OpenCheckpoint | CheckpointAbsent, *, seeded: bool,
            retained: tuple[OpenCheckpoint, ...], closed: tuple[ClosedCheckpoint, ...],
            drop: SlotEvent | None) -> None:
    row = encode_record(record) if isinstance(record, OpenCheckpoint) else {}
    if event.id:
        row["slot_event"] = event._asdict()
    if seeded:
        row["seeded"] = True
    row["closed"] = [item.encode() for item in closed]
    if drop is not None:
        row["drop"] = drop._asdict()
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
        closed = current.closed
        if isinstance(replacement, CheckpointAbsent):
            closed = (*closed, ClosedCheckpoint(CheckpointIdentity.from_record(expected)))
        publish(path, event, record, seeded=current.seeded, retained=retained, closed=closed, drop=current.drop)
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


def record_stamp(record: OpenCheckpoint) -> SlotEvent:
    return SlotEvent(record.checkpoint_time,
                     record.event_id or f"checkpoint:{record.commit}:{record.checkpoint_time}")


def superseded(record: OpenCheckpoint, event: SlotEvent, slot: CheckpointSlot, *, seeded: bool) -> bool:
    if event.id == slot.event.id or (slot.drop is not None and event <= slot.drop):
        return True
    identity = CheckpointIdentity.from_record(record)
    for item in slot.closed:
        if item.identity.matches(identity):
            if seeded and item.replacement is not None and any(
                    void.voided and void.identity.matches(item.replacement) for void in slot.closed):
                continue
            return True
    return any(record.commit == old.commit and
               (event <= record_stamp(old) or old.checkpoint_time == event.time and not old.event_id)
               for old in slot.records)


def apply_change(state_dir: Path, change: dict[str, object], *,
                 seed_outside_merge: Callable[[OpenCheckpoint], bool] | None = None) -> bool:
    """Reconcile a history event with the checkpoints and the last phase drop."""
    action = string(change, "action")
    if action in ("save", "seed"):
        record = decode_record(fields(change["record"]))
        unit_id, phase = record.unit_id, record.phase
    elif action in ("drop", "seed-drop", "void", "seed-void"):
        record = CheckpointAbsent()
        unit_id, phase = staff.StaffId(string(change, "unit_id")), string(change, "phase")
    else:
        raise ValueError(f"unknown checkpoint action {action}")
    event = SlotEvent(checkpoint_timestamp(change["event_time"]), string(change, "event_id"))
    if isinstance(record, OpenCheckpoint) and (
            record.checkpoint_time != event.time or record.event_id and record.event_id != event.id):
        raise ValueError("the checkpoint does not match the save event")
    path = checkpoint_path(state_dir, unit_id, phase)
    seeded = action.startswith("seed")
    if seeded:
        observed = read_slot(path)
        if isinstance(observed, EvidenceUnavailable):
            raise ValueError(observed.reason)
        if isinstance(observed, CheckpointSlot) and (
                (observed.records and not observed.seeded)
                or (isinstance(record, OpenCheckpoint) and superseded(record, event, observed, seeded=True))):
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
        if isinstance(slot, CheckpointAbsent):
            slot = CheckpointSlot(SlotEvent(-math.inf, ""), slot, seeded)
        if seeded and slot.records and not slot.seeded:
            return False
        records = slot.records
        closed = slot.closed
        drop = slot.drop
        opened = False
        if action in ("drop", "seed-drop"):
            if drop is not None and event <= drop:
                return False
            drop = event
            records = tuple(old for old in records if record_stamp(old) > event)
            closed = tuple(item for item in closed if item.identity.time >= event.time)
        elif action in ("void", "seed-void"):
            target_id = change.get("voided_event_id", "")
            if not isinstance(target_id, str):
                raise ValueError("invalid voided event ID")
            target = CheckpointIdentity(string(change, "commit").lower(), checkpoint_timestamp(change["time"]), target_id)
            if (target.time > event.time or (drop is not None and target.time < drop.time)
                    or any(item.identity.matches(target) and (item.voided or not seeded) for item in closed)):
                return False
            closed = (*closed, ClosedCheckpoint(target, voided=True))
            records = tuple(old for old in records if not target.matches(CheckpointIdentity.from_record(old)))
        elif isinstance(record, OpenCheckpoint):
            if superseded(record, event, slot, seeded=seeded):
                return False
            deadline = time.monotonic() + GIT_SECONDS
            identity = CheckpointIdentity.from_record(record)
            replacement = next((old for old in records if event < record_stamp(old) and
                                contains_checkpoint(old, record, deadline)), None)
            if replacement is not None:
                closed = (*closed, ClosedCheckpoint(identity, CheckpointIdentity.from_record(replacement)))
            else:
                removed = tuple(old for old in records
                                if record_stamp(old) < event and contains_checkpoint(record, old, deadline))
                closed = (*closed, *(ClosedCheckpoint(CheckpointIdentity.from_record(old), identity) for old in removed))
                records = tuple(old for old in records if old not in removed)
                closed = tuple(item for item in closed if not item.identity.matches(identity))
                if outside_merge:
                    previous = next((old for old in removed if old.commit == record.commit), None)
                    if previous is not None:
                        record = record._replace(report=previous.report)
                    records = (*records, record)
                    opened = True
                else:
                    closed = (*closed, ClosedCheckpoint(identity))
        records = tuple(sorted(records, key=record_stamp, reverse=True))
        primary = records[0] if records else CheckpointAbsent()
        publish(path, max(event, slot.event), primary, seeded=seeded, retained=records[1:], closed=closed, drop=drop)
        return opened if action in ("save", "seed") else not seeded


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
    history_file: Path | None = None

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
        history = Path(string(row, "history_file")) if "history_file" in row else None
        pending.append(PendingChange(change, staff.StaffId(string(row, "unit_id")), string(row, "unit"),
                                     string(row, "phase"), event, checkpoint, history))
    return tuple(sorted(pending, key=lambda item: item.event))


def write_pending(state_dir: Path, pending: tuple[PendingChange, ...]) -> None:
    rows: list[dict[str, object]] = []
    for item in pending:
        row: dict[str, object] = dict(change=item.change, unit_id=item.unit_id, unit=item.unit, phase=item.phase)
        if item.history_file is not None:
            row["history_file"] = str(item.history_file)
        rows.append(row)
    write_text_atomic(store_dir(state_dir) / "pending.json", json.dumps(rows, allow_nan=False) + "\n")


def queue_change(change: dict[str, object], member: staff.StaffRow, phase: str, *,
                 history: tuple[Path, Callable[[], None]] | None = None) -> None:
    _ = string({"phase": phase}, "phase")
    state_dir = stall_watch_state_dir()
    folder = store_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / "pending.lock"):
        pending = pending_changes(state_dir)
        event = SlotEvent(checkpoint_timestamp(change["event_time"]), string(change, "event_id"))
        if not any(item.event.id == event.id for item in pending):
            checkpoint = decode_record(fields(change["record"])) if change["action"] == "save" else None
            history_file = history[0] if history is not None else None
            write_pending(state_dir, (*pending, PendingChange(change, member.id, member.name, phase, event,
                                                             checkpoint, history_file)))
        if history is not None:
            history[1]()


def history_committed(item: PendingChange) -> bool:
    if item.history_file is None:
        return True
    invalid = False
    for line in read_text(item.history_file, lock_history=True).splitlines():
        if not line.strip():
            continue
        try:
            row = fields(cast(object, json.loads(line)))
        except (ValueError, RecursionError):
            invalid = True
            continue
        if row.get("event_id") == item.event.id:
            return True
    if invalid:
        raise ValueError(f"{item.history_file}: cannot verify pending event {item.event.id}")
    return False


def drain_pending(state_dir: Path | None = None, *, deadline: float = math.inf, wait: bool = True) -> bool:
    """Deliver changes in order within each slot. Retain changes for failed slots."""
    state_dir = stall_watch_state_dir() if state_dir is None else state_dir
    sent = False
    if not pending_changes(state_dir):
        return sent
    with file_lock.exclusive(store_dir(state_dir) / "pending.lock", wait=wait) as lock:
        if lock is file_lock.LockResult.BUSY:
            return sent
        pending = pending_changes(state_dir)
        blocked: set[tuple[staff.StaffId, str]] = set()
        retained: list[PendingChange] = []
        for index, item in enumerate(pending):
            if time.monotonic() >= deadline:
                break
            slot = item.unit_id, item.phase
            if slot in blocked:
                retained.append(item)
                continue
            try:
                if history_committed(item):
                    sent = record_change(item.change, state_dir=state_dir) or sent
            except (OSError, ValueError, KeyError, OverflowError, RuntimeError, subprocess.TimeoutExpired) as error:
                blocked.add(slot)
                retained.append(item)
                reason = " ".join(str(error).split())
                print(f"checkpoint store: {item.unit} phase {item.phase}: {reason}", file=sys.stderr)
                continue
            write_pending(state_dir, (*retained, *pending[index + 1:]))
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


def retired_repository(repository: Path, commit: str) -> Path:
    if not repository.is_absolute():
        raise ValueError("the retirement record has no absolute repository path")
    result = subprocess.run(["git", "-C", str(repository), "rev-parse", "--path-format=absolute", "--git-common-dir",
                             "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}"],
                            capture_output=True, text=True, check=False, timeout=GIT_SECONDS)
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 2 or lines[1] != commit:
        raise ValueError(f"{repository}: cannot verify checkpoint {commit}")
    return Path(lines[0])


def from_event(owner: staff.StaffRow, parent: staff.StaffId, event: dict[str, object], *,
               retired_checkout: Callable[[], Path] | None = None) -> OpenCheckpoint:
    """Resolve a checkpoint source, including events from before the store."""
    recorded = event.get("checkpoint_repository")
    if isinstance(recorded, str) and Path(recorded).is_absolute():
        repository = Path(recorded)
    else:
        recorded = event.get("working_dir")
        folder = Path(recorded) if isinstance(recorded, str) and recorded else Path(".")
        try:
            if not folder.is_absolute() or not folder.is_dir():
                raise ValueError("checkpoint worktree is unavailable")
            repository = git_files.locate(folder).common_dir
        except (OSError, ValueError, RuntimeError):
            location = owner.worktree
            if (retired_checkout is not None and isinstance(location, staff.RemovedWorktree)
                    and folder.is_relative_to(location.path)
                    and staff.worktree_host(location.machine) == staff.worktree_host(remote.local_machine())):
                repository = retired_repository(retired_checkout(), string(event, "checkpoint_commit").lower())
            elif (isinstance(location, staff.PresentWorktree)
                  and (staff.is_owner() or staff.worktree_host(location.machine) ==
                       staff.worktree_host(remote.local_machine()))):
                repository = git_files.locate(location.path).common_dir
            else:
                raise ValueError(f"{owner.name}: checkpoint repository is unavailable") from None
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
