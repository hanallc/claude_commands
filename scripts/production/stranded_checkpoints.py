#!/usr/bin/env python3
"""Check open checkpoints against merge evidence."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import math
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

from scripts.direct import plan_history
from scripts.lib import unit_runs
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.production import checkpoint_store, land_queue, land_runs, staff, waits_on
from scripts.production.stall_watch_config import finite_timestamp, stall_watch_state_dir


def time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("checkpoint evidence deadline expired")
    return left


def commits(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError("expected a list of commits")
    hashes: list[str] = []
    for commit in cast(list[object], raw):
        if not isinstance(commit, str) or not checkpoint_store.HASH.fullmatch(commit.lower()):
            raise ValueError("invalid commit hash")
        hashes.append(commit.lower())
    return tuple(hashes)


class MergeEvidence(NamedTuple):
    queued: tuple[str, ...]
    running: tuple[str, ...]
    landed: tuple[str, ...]
    queue_times: tuple[tuple[str, float], ...] = ()


class CheckpointLanded(NamedTuple):
    """The commit is on main or has a successful merge result."""


class CheckpointInMerge(NamedTuple):
    """A running merge or a queued row names the commit."""


class CheckpointQueued(NamedTuple):
    added: float


class CheckpointOutsideMerge(NamedTuple):
    """The commit is outside main and the merge line."""


def lands() -> MergeEvidence | checkpoint_store.EvidenceUnavailable:
    """Read each land input strictly. Keep all records in place."""
    source = land_queue.line_path()
    try:
        line = cast(object, json.loads(checkpoint_store.read_text(source)))
        if not isinstance(line, list):
            raise ValueError("expected a list of merge rows")
        queued: list[str] = []
        queue_times: list[tuple[str, float]] = []
        for item in cast(list[object], line):
            row = checkpoint_store.fields(item)
            _ = checkpoint_store.string(row, "label")
            added = datetime.fromisoformat(checkpoint_store.string(row, "added"))
            if added.tzinfo is None:
                added = added.replace(tzinfo=UTC)
            hashes = commits(row["commits"])
            batch = row["batch"]
            if not isinstance(batch, str):
                raise ValueError("invalid merge batch path")
            if not hashes and not batch:
                raise ValueError("merge row has no commits or batch")
            if batch:
                source = Path(batch)
                contents = checkpoint_store.read_text(source)
                entries = land_queue._parse_batch_entries(contents.splitlines(), require_all=True)  # pyright: ignore[reportPrivateUsage]
                if not entries:
                    raise ValueError("merge batch is unreadable or empty")
                hashes += tuple(entry.row.commit.lower() for entry in entries)
                source = land_queue.line_path()
            queued.extend(hashes)
            queue_times.extend((commit, added.timestamp()) for commit in hashes)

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
                row = checkpoint_store.fields(cast(object, json.loads(checkpoint_store.read_text(path))))
            except FileNotFoundError:
                continue
            pid = row["pid"]
            if type(pid) is not int or pid < 1 or path.stem != str(pid):
                raise ValueError("invalid running merge PID")
            started = checkpoint_store.string(row, "start")
            hashes = commits(row["commits"])
            owners = row.get("owners", [])
            if (not isinstance(owners, list) or not all(isinstance(owner, str) for owner in cast(list[object], owners))
                    or not isinstance(row.get("group_id", ""), str)):
                raise ValueError("invalid running merge owners or group")
            owner = process_start(pid)
            if isinstance(owner, Unreadable):
                return checkpoint_store.EvidenceUnavailable(f"{source}: {owner.reason}")
            if isinstance(owner, Started) and owner.start == started:
                running.extend(hashes)

        source = land_runs.results_path()
        try:
            results = checkpoint_store.read_text(source).splitlines()
        except FileNotFoundError:
            results = []
        landed: list[str] = []
        for number, text in enumerate(results, 1):
            try:
                row = checkpoint_store.fields(cast(object, json.loads(text)))
                (commit,) = commits([row["commit"]])
                _ = datetime.fromisoformat(checkpoint_store.string(row, "time"))
                if (type(row["landed"]) is not bool
                        or not all(isinstance(row[key], str) for key in
                                   ("production", "unit", "phase", "step", "state", "detail"))
                        or not isinstance(row.get("group_id", ""), str)):
                    raise ValueError("invalid merge result")
                if row["landed"]:
                    landed.append(commit)
            except (ValueError, KeyError, RecursionError) as error:
                return checkpoint_store.EvidenceUnavailable(f"{source} line {number}: {error}")
        return MergeEvidence(tuple(queued), tuple(running), tuple(landed), tuple(queue_times))
    except (OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
        return checkpoint_store.EvidenceUnavailable(f"{source}: {error}")


def checkpoint_git(record: checkpoint_store.OpenCheckpoint, args: list[str], deadline: float, *, input_text: str = ""
                   ) -> subprocess.CompletedProcess[str]:
    return checkpoint_store.checkpoint_git(record, args, input_text=input_text,
                                           timeout=min(time_left(deadline), checkpoint_store.GIT_SECONDS))


def refresh_main(record: checkpoint_store.OpenCheckpoint, deadline: float) -> None:
    result = checkpoint_git(record, ["fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"], deadline)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Git fetch exit {result.returncode}")


def known_tips(record: checkpoint_store.OpenCheckpoint, tips: tuple[str, ...], deadline: float) -> set[str]:
    if not tips:
        return set()
    result = checkpoint_git(record, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], deadline,
                            input_text="\n".join(tips) + "\n")
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Git cat-file exit {result.returncode}")
    known: set[str] = set()
    for tip, line in zip(tips, result.stdout.splitlines(), strict=True):
        if line == f"{tip} missing":
            continue
        commit, _, kind = line.partition(" ")
        if kind != "commit" or not commit.startswith(tip) or len(commit) not in (40, 64):
            raise ValueError(f"Git cannot verify merge tip {tip}: {line}")
        known.add(tip)
    return known


def checkpoint_state(record: checkpoint_store.OpenCheckpoint, evidence: MergeEvidence, *, deadline: float = math.inf) -> (
        CheckpointLanded | CheckpointInMerge | CheckpointQueued | CheckpointOutsideMerge
        | checkpoint_store.EvidenceUnavailable):
    """Check the checkpoint against main and the commits in the merge line."""
    if land_runs.holds(evidence.landed, record.commit):
        return CheckpointLanded()
    try:
        main = checkpoint_git(record, ["merge-base", "--is-ancestor", record.commit, "origin/main"], deadline)
        if main.returncode == 0:
            return CheckpointLanded()
        if main.returncode != 1:
            raise ValueError(main.stderr.strip() or f"Git exit {main.returncode}")
        def carries(tips: tuple[str, ...]) -> bool:
            if land_runs.holds(tips, record.commit):
                return True
            carried = waits_on.read_carried(tips, lambda args, words: checkpoint_git(
                record, args, deadline, input_text=words))
            if isinstance(carried, waits_on.CarryUnavailable):
                raise ValueError(carried.reason)
            return land_runs.holds(carried, record.commit)

        known = known_tips(record, tuple(dict.fromkeys((*evidence.running, *evidence.queued))), deadline)
        if carries(tuple(tip for tip in evidence.running if tip in known)):
            return CheckpointInMerge()
        queued = tuple(tip for tip in evidence.queued if tip in known)
        if not carries(queued):
            return CheckpointOutsideMerge()
        for tip, added in sorted(evidence.queue_times, key=lambda row: row[1]):
            if tip not in known:
                continue
            result = checkpoint_git(record, ["merge-base", "--is-ancestor", record.commit, tip], deadline)
            if result.returncode == 0:
                return CheckpointQueued(added)
            if result.returncode != 1:
                raise ValueError(result.stderr.strip() or f"Git exit {result.returncode}")
        return CheckpointInMerge()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return checkpoint_store.EvidenceUnavailable(f"{record.repository}: {error}")


def previous_sightings(path: Path, tick: int) -> dict[str, float]:
    """Take the previous tick's sightings. A failed tick clears the sequence."""
    try:
        text = checkpoint_store.read_text(path)
    except FileNotFoundError:
        return {}
    path.unlink()
    state = checkpoint_store.fields(cast(object, json.loads(text)))
    if state["tick"] != tick - 1:
        return {}
    return {key: finite_timestamp(value) for key, value in checkpoint_store.fields(state["first_seen"]).items()}


def seed_outside_merge(record: checkpoint_store.OpenCheckpoint) -> bool:
    evidence = lands()
    if isinstance(evidence, checkpoint_store.EvidenceUnavailable):
        raise ValueError(evidence.reason)
    result = checkpoint_state(record, evidence)
    if isinstance(result, checkpoint_store.EvidenceUnavailable):
        raise ValueError(result.reason)
    return isinstance(result, CheckpointOutsideMerge)


def save_checkpoint(state_dir: Path, record: checkpoint_store.OpenCheckpoint, *, seed: bool = False) -> bool:
    change: dict[str, object] = {
        "action": "seed" if seed else "save",
        "record": checkpoint_store.encode_record(record),
        "event_id": record.event_id or f"checkpoint:{record.commit}:{record.checkpoint_time}",
        "event_time": record.checkpoint_time,
    }
    return checkpoint_store.apply_change(state_dir, change, seed_outside_merge=seed_outside_merge)


type HistorySlot = tuple[staff.StaffId, str]


class HistoryCandidates(NamedTuple):
    events: dict[HistorySlot, dict[str, object]]
    problems: dict[HistorySlot, str]
    unreadable: tuple[str, ...]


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
                if slot in candidates and checkpoint_store.history_stamp(event) < checkpoint_store.history_stamp(candidates[slot]):
                    continue
                _ = checkpoint_store.history_stamp(event)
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
    owners = {row.id: row for row in snapshot.all_rows
              if row.kind == "unit" and isinstance(row.parent, staff.ReportsTo)}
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
            stamp = checkpoint_store.history_stamp(event)
            change: dict[str, object] = {"event_id": stamp.id, "event_time": stamp.time}
            if event["event_type"] == "checkpoint":
                checkpoint = checkpoint_store.from_event(owner, owner.parent.id, event)
                change.update(action="seed", record=checkpoint_store.encode_record(checkpoint))
            else:
                change.update(action="seed-drop", unit_id=unit_id, phase=phase)
            if checkpoint_store.record_change(change, state_dir=state_dir, seed_outside_merge=seed_outside_merge):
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
    keys = checkpoint_store.fields(review_hold.read_message_keys(directory, require_readable=True))
    state = checkpoint_store.fields(keys.get(key, {}))
    if state.get("once_confirmed") is True:
        return True
    last = checkpoint_store.fields(state.get("last", {}))
    handoffs = checkpoint_store.fields(state.get("handoffs", {}))
    pending = checkpoint_store.fields(state.get("pending", {}))
    pause = checkpoint_store.fields(state.get("pause_acceptance", {}))
    for recipient, at in last.items():
        if not isinstance(at, str) or recipient in pending or pause.get(recipient) == at:
            continue
        handoff = checkpoint_store.fields(handoffs.get(recipient, {}))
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
                request = checkpoint_store.fields(cast(object, json.load(sys.stdin)))
                print(json.dumps(notice_receipt(checkpoint_store.string(request, "key"))))
                return 0
            case ["show" | "apply" as command]:
                if not staff.is_owner():
                    raise ValueError(f"the checkpoint store is on {staff.OWNER_MACHINE}")
                if command == "apply":
                    change = checkpoint_store.fields(cast(object, json.load(sys.stdin)))
                    if checkpoint_store.apply_change(state_dir, change, seed_outside_merge=seed_outside_merge):
                        print("applied")
                else:
                    store = checkpoint_store.open_checkpoints(state_dir)
                    records = [checkpoint_store.encode_record(row) for row in store.records]
                    print(json.dumps({"records": records, "problems": store.problems}))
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
