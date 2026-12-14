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
from urllib.parse import urlsplit

from scripts.agents import retirement_journal
from scripts.direct import pass_record, plan_history
from scripts.lib import unit_runs
from scripts.lib.proc_text import read_proc_text
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.lib.process_stat import PROC_ROOT
from scripts.production import checkpoint_store, land_queue, land_runs, production_doc, staff, waits_on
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


class MergeSource(NamedTuple):
    repository: Path | None = None
    remote: str = ""
    destination: str = ""
    problem: str = ""


class MergeRow(NamedTuple):
    commits: tuple[str, ...]
    source: MergeSource
    added: float | None = None


class MergeEvidence(NamedTuple):
    queued: tuple[str, ...]
    running: tuple[str, ...]
    landed: tuple[str, ...]
    queue_rows: tuple[MergeRow, ...] = ()
    running_rows: tuple[MergeRow, ...] = ()


class CheckpointLanded(NamedTuple):
    """The commit is on main or has a successful merge result."""


class CheckpointInMerge(NamedTuple):
    """A running merge or a queued row names the commit."""


class CheckpointQueued(NamedTuple):
    added: float


class CheckpointOutsideMerge(NamedTuple):
    """The commit is outside main and the merge line."""


def merge_source(row: dict[str, object], destinations: dict[str, MergeSource], *, destination: str = "") -> MergeSource:
    repository, remote, recorded = (row.get(name, "") for name in ("repository", "remote", "destination"))
    if not isinstance(repository, str) or not isinstance(remote, str) or not isinstance(recorded, str):
        raise ValueError("invalid merge row repository")
    destination = recorded or destination
    if repository:
        path = Path(repository)
        if not path.is_absolute():
            raise ValueError("merge row repository must be an absolute path")
        return MergeSource(path, remote, destination)
    if not destination:
        return MergeSource(remote=remote)
    if destination not in destinations:
        try:
            path = production_doc.read_production(destination).checkout
            destinations[destination] = MergeSource(path, destination=destination)
        except (OSError, ValueError, production_doc.Refusal, staff.StaffRefused) as error:
            # The staff document path can identify the repository even if its contents are unavailable.
            path = None
            reference = destination
            try:
                owner = staff.showrunner_owner(destination)
                reference = owner.id
                doc, tree = owner.doc, owner.worktree
                if (isinstance(doc, (staff.LiveDoc, staff.WrappedDoc))
                        and staff.same_worktree_host(doc.machine, staff.OWNER_MACHINE)):
                    path = doc.path.parent
                elif isinstance(tree, staff.PresentWorktree) and staff.same_worktree_host(tree.machine, staff.OWNER_MACHINE):
                    path = tree.path
            except (OSError, ValueError, staff.StaffRefused):
                pass
            destinations[destination] = MergeSource(path, destination=reference, problem=str(error))
    return destinations[destination]._replace(remote=remote)


def running_destination(pid: int, start: str) -> str:
    arguments = read_proc_text(PROC_ROOT / str(pid) / "cmdline").rstrip("\0").split("\0")
    if process_start(pid) != Started(start):
        return ""
    if len(arguments) > 1 and Path(arguments[1]).name == "merge_checkpoint.py":
        words = arguments[2:]
    elif arguments[1:3] == ["-m", "scripts.production.merge_checkpoint"]:
        words = arguments[3:]
    else:
        return ""
    for index, word in enumerate(words):
        if word == "--":
            break
        if word == "--production" and index + 1 < len(words):
            return words[index + 1]
        if word.startswith("--production="):
            return word.removeprefix("--production=")
    return ""


def lands() -> MergeEvidence | checkpoint_store.EvidenceUnavailable:
    """Read each land input strictly. Keep all records in place."""
    source = land_queue.line_path()
    try:
        line = cast(object, json.loads(checkpoint_store.read_text(source)))
        if not isinstance(line, list):
            raise ValueError("expected a list of merge rows")
        queued: list[str] = []
        queue_rows: list[MergeRow] = []
        destinations: dict[str, MergeSource] = {}
        claimed_sources: dict[str, MergeSource] = {}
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
            facts = merge_source(row, destinations)
            group = row.get("claimed_by")
            if isinstance(group, str) and group:
                _ = claimed_sources.setdefault(group, facts)
            queued.extend(hashes)
            queue_rows.append(MergeRow(hashes, facts, added.timestamp()))

        source = land_runs.lands_dir()
        try:
            paths = tuple(source.iterdir())
        except FileNotFoundError:
            paths = ()
        running: list[str] = []
        running_rows: list[MergeRow] = []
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
            group = row.get("group_id", "")
            if (not isinstance(owners, list) or not all(isinstance(owner, str) for owner in cast(list[object], owners))
                    or not isinstance(group, str)):
                raise ValueError("invalid running merge owners or group")
            owner = process_start(pid)
            if isinstance(owner, Unreadable):
                return checkpoint_store.EvidenceUnavailable(f"{source}: {owner.reason}")
            if isinstance(owner, Started) and owner.start == started:
                running.extend(hashes)
                facts = merge_source(row, destinations)
                if facts == MergeSource():
                    facts = claimed_sources.get(group, facts)
                if facts == MergeSource() and group:
                    from scripts.production import merge_group_record

                    try:
                        destination = merge_group_record.load(group).pinned.production
                        facts = merge_source(row, destinations, destination=destination)
                    except (OSError, ValueError, KeyError) as error:
                        facts = MergeSource(problem=str(error))
                elif facts == MergeSource():
                    try:
                        facts = merge_source(row, destinations, destination=running_destination(pid, started))
                    except OSError as error:
                        facts = MergeSource(problem=str(error))
                running_rows.append(MergeRow(hashes, facts))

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
        return MergeEvidence(tuple(queued), tuple(running), tuple(landed), tuple(queue_rows), tuple(running_rows))
    except (OSError, ValueError, KeyError, RecursionError, OverflowError, production_doc.Refusal,
            staff.StaffRefused) as error:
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


def git_output(record: checkpoint_store.OpenCheckpoint, args: list[str], deadline: float, *,
               missing_remote: bool = False) -> str:
    result = checkpoint_git(record, args, deadline)
    if result.returncode and not (missing_remote and result.returncode == 2):
        raise ValueError(result.stderr.strip() or f"Git exit {result.returncode}")
    return result.stdout.strip()


def repository_identity(remote: str) -> tuple[str, str]:
    if "://" in remote:
        url = urlsplit(remote)
        host, path = url.hostname or "", url.path
    else:
        host, colon, path = remote.partition(":")
        if not colon or "/" in host:
            return "", remote.rstrip("/")
        host = host.rsplit("@", 1)[-1]
    return host.lower(), path.strip("/").removesuffix(".git") if host else path.rstrip("/")


def merge_carry(record: checkpoint_store.OpenCheckpoint, rows: tuple[MergeRow, ...],
                local: set[str], deadline: float) -> CheckpointInMerge | CheckpointQueued | None:
    grouped: dict[MergeSource, list[MergeRow]] = {}
    for row in rows:
        grouped.setdefault(row.source, []).append(row)
    candidates: list[tuple[float | None, str, checkpoint_store.OpenCheckpoint]] = []
    origin: tuple[str, str] | None = None
    common: str | None = None
    for facts, tips in grouped.items():
        repository, remote, destination, problem = facts
        source = record
        commits = tuple(dict.fromkeys(commit for row in tips for commit in row.commits))
        known = local
        if repository is not None or remote:
            source = record._replace(repository=repository, repository_host="") if repository is not None else record
            same = False
            try:
                if repository is not None and not remote and record.repository_host in ("", staff.OWNER_MACHINE):
                    args = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
                    if common is None:
                        common = git_output(record, args, deadline)
                    same = git_output(source, args, deadline) == common
                if not same:
                    args = ["remote", "get-url", "origin"]
                    if origin is None:
                        origin = repository_identity(git_output(record, args, deadline, missing_remote=True))
                    if not remote:
                        remote = git_output(source, args, deadline, missing_remote=True)
                    same = bool(remote and origin == repository_identity(remote))
                if not same and (not problem or (origin is not None and origin[1] and remote)):
                    continue
            except (OSError, ValueError, subprocess.TimeoutExpired):
                if not problem:
                    raise
            if same:
                known = known_tips(source, commits, deadline)
                missing = next((commit for commit in commits if commit not in known), None)
                if missing is not None:
                    raise ValueError(f"{source.repository}: cannot verify merge tip {missing}")
            else:
                source = record
        if (problem and destination == record.parent and source is record
                and any(commit not in known for commit in commits)):
            raise ValueError(problem)
        for row in tips:
            candidates.extend((row.added, commit, source) for commit in row.commits if commit in known)
    for added, commit, source in sorted(candidates, key=lambda item: item[0] if item[0] is not None else -math.inf):
        if land_runs.holds((commit,), record.commit):
            return CheckpointInMerge() if added is None else CheckpointQueued(added)
        result = checkpoint_git(source, ["merge-base", "--is-ancestor", record.commit, commit], deadline)
        if result.returncode == 0:
            return CheckpointInMerge() if added is None else CheckpointQueued(added)
        if result.returncode != 1:
            raise ValueError(result.stderr.strip() or f"Git exit {result.returncode}")
    return None


def local_tips(rows: tuple[MergeRow, ...], legacy: tuple[str, ...]) -> tuple[str, ...]:
    if not rows:
        return legacy
    return tuple(commit for row in rows for commit in row.commits
                 if row.source.problem or (row.source.repository is None and not row.source.remote))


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

        queued = local_tips(evidence.queue_rows, evidence.queued)
        running = local_tips(evidence.running_rows, evidence.running)
        known = known_tips(record, tuple(dict.fromkeys((*running, *queued))), deadline)
        if evidence.running_rows:
            if merge_carry(record, evidence.running_rows, known, deadline) is not None:
                return CheckpointInMerge()
        elif carries(tuple(tip for tip in running if tip in known)):
            return CheckpointInMerge()
        if evidence.queue_rows:
            queued_state = merge_carry(record, evidence.queue_rows, known, deadline)
            return queued_state if queued_state is not None else CheckpointOutsideMerge()
        return CheckpointInMerge() if carries(tuple(tip for tip in queued if tip in known)) else CheckpointOutsideMerge()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return checkpoint_store.EvidenceUnavailable(f"{record.repository}: {error}")


def previous_sightings(path: Path, tick: int) -> tuple[dict[str, float], str]:
    """Take the previous sightings and the next record in rotation."""
    try:
        text = checkpoint_store.read_text(path)
    except FileNotFoundError:
        return {}, ""
    path.unlink()
    state = checkpoint_store.fields(cast(object, json.loads(text)))
    cursor = state.get("next", "")
    if not isinstance(cursor, str):
        raise ValueError(f"{path}: invalid checkpoint cursor")
    sightings = ({key: finite_timestamp(value) for key, value in checkpoint_store.fields(state["first_seen"]).items()}
                 if state["tick"] == tick - 1 else {})
    return sightings, cursor


def seed_outside_merge(record: checkpoint_store.OpenCheckpoint) -> bool:
    evidence = lands()
    if isinstance(evidence, checkpoint_store.EvidenceUnavailable):
        raise ValueError(evidence.reason)
    result = checkpoint_state(record, evidence)
    if isinstance(result, checkpoint_store.EvidenceUnavailable):
        raise ValueError(result.reason)
    return isinstance(result, (CheckpointOutsideMerge, CheckpointQueued))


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
    events: dict[HistorySlot, list[dict[str, object]]]
    problems: dict[HistorySlot, str]
    unreadable: tuple[str, ...]


def checkpoint_history(path: Path) -> plan_history.CompleteRunHistory | plan_history.IncompleteRunHistory:
    """Read the history before its report reader removes voided checkpoints."""
    try:
        lines = checkpoint_store.read_text(path, lock_history=True).splitlines()
    except (OSError, ValueError):
        return plan_history.IncompleteRunHistory([])
    events: list[dict[str, object]] = []
    complete = True
    for line in lines:
        try:
            event = pass_record.json_object(line)
        except RecursionError:
            event = None
        if event is None:
            complete = False
            continue
        kind = event.get("event_type")
        if not isinstance(kind, str) or not kind or (
                kind == "phase_started" and not all(pass_record.string(event.get(key))
                                                    for key in ("phase_id", "phase_instance_id"))):
            complete = False
        events.append(event)
    if complete and events and events[0].get("event_type") == "run_started":
        return plan_history.CompleteRunHistory(events)
    return plan_history.IncompleteRunHistory(events)


def history_candidates(owners: frozenset[staff.StaffId]) -> HistoryCandidates:
    """Read checkpoint saves, voids and drops from local run histories."""
    candidates: dict[HistorySlot, list[dict[str, object]]] = {}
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
        history = checkpoint_history(path)
        if isinstance(history, plan_history.IncompleteRunHistory):
            reason = f"{path}: run history is incomplete"
            phases = {phase for event in history.events if isinstance(phase := event.get("phase_id"), str) and phase}
            if phases:
                problems.update(((owner, phase), reason) for phase in phases)
            else:
                affected[owner] = reason
            continue
        working_dirs: dict[str, str] = {}
        checkpoints = {identity: row for row in history.events if row.get("event_type") == "checkpoint"
                       and isinstance(identity := row.get("event_id"), str)}
        for event in history.events:
            instance = event.get("phase_instance_id")
            if event.get("event_type") == "phase_started" and isinstance(instance, str):
                working_dirs[instance] = str(event.get("working_dir") or start.get("working_dir") or "")
            if event.get("event_type") not in ("checkpoint", "phase_dropped", pass_record.CHECKPOINT_VOIDED):
                continue
            phase = event.get("phase_id")
            if not isinstance(phase, str) or not phase:
                affected[owner] = f"{path}: history event has no phase"
                continue
            slot = owner, phase
            try:
                _ = checkpoint_store.history_stamp(event)
                if event.get("event_type") == pass_record.CHECKPOINT_VOIDED:
                    target = checkpoints[checkpoint_store.string(event, "voided_event_id")]
                    if target.get("phase_id") != phase:
                        raise ValueError("void names a checkpoint from another phase")
                    event = {**event, "voided_time": checkpoint_store.history_stamp(target).time,
                             "checkpoint_commit": target["checkpoint_commit"]}
            except (ValueError, KeyError, OverflowError) as error:
                problems[slot] = f"{path}: {error}"
                continue
            working_dir = working_dirs.get(instance, "") if isinstance(instance, str) else ""
            candidates.setdefault(slot, []).append(
                {**event, "working_dir": event.get("working_dir") or working_dir or start.get("working_dir")})
    for owner, reason in affected.items():
        phases = [phase for unit_id, phase in candidates if unit_id == owner]
        if phases:
            problems.update(((owner, phase), reason) for phase in phases)
        else:
            unreadable.append(f"{owner}: {reason}")
    return HistoryCandidates(candidates, problems, tuple(unreadable))


def seed_changes(owner: staff.StaffRow, phase: str, events: list[dict[str, object]]) -> (
        tuple[list[dict[str, object]], list[str]]):
    assert isinstance(owner.parent, staff.ReportsTo)
    ordered = sorted(events, key=checkpoint_store.history_stamp)
    drop = next((event for event in reversed(ordered) if event["event_type"] == "phase_dropped"), None)
    first = checkpoint_store.history_stamp(drop) if drop is not None else None
    events_after_drop = [event for event in ordered
                         if first is None or checkpoint_store.history_stamp(event) > first]
    voids = [event for event in events_after_drop if event["event_type"] == pass_record.CHECKPOINT_VOIDED]
    voided = {checkpoint_store.string(event, "voided_event_id") for event in voids}
    saves = [event for event in events_after_drop
             if event["event_type"] == "checkpoint" and checkpoint_store.history_stamp(event).id not in voided]
    changes: list[dict[str, object]] = []
    problems: list[str] = []
    for event in ([drop] if drop is not None else []) + voids + saves:
        stamp = checkpoint_store.history_stamp(event)
        change: dict[str, object] = {"event_id": stamp.id, "event_time": stamp.time}
        if event["event_type"] == "checkpoint":
            try:
                checkpoint = checkpoint_store.from_event(owner, owner.parent.id, event,
                                                         retired_checkout=lambda: retirement_checkout(owner))
            except (OSError, ValueError, KeyError, OverflowError, RuntimeError, subprocess.TimeoutExpired) as error:
                problems.append(str(error))
                continue
            change.update(action="seed", record=checkpoint_store.encode_record(checkpoint))
        elif event is drop:
            change.update(action="seed-drop", unit_id=owner.id, phase=phase)
        elif event["event_type"] == pass_record.CHECKPOINT_VOIDED:
            change.update(action="seed-void", unit_id=owner.id, phase=phase, commit=event["checkpoint_commit"],
                          time=event["voided_time"], voided_event_id=event["voided_event_id"])
        changes.append(change)
    return changes, problems


def retirement_checkout(owner: staff.StaffRow) -> Path:
    location = retirement_journal.saved_retirement(owner).get("checkout")
    if not isinstance(location, str) or not location:
        raise ValueError("the retirement record has no repository")
    return Path(location)


def seed(state_dir: Path, snapshot: staff.StaffSnapshot) -> int:
    owners = {row.id: row for row in snapshot.all_rows
              if row.kind == "unit" and isinstance(row.parent, staff.ReportsTo)}
    history = history_candidates(frozenset(owners))
    applied: list[checkpoint_store.OpenCheckpoint] = []
    failed = bool(history.problems or history.unreadable)
    for (unit_id, phase), reason in sorted(history.problems.items()):
        print(f"checkpoint seed: {owners[unit_id].name} phase {phase}: {reason}", file=sys.stderr)
    for reason in history.unreadable:
        print(f"checkpoint seed: {reason}", file=sys.stderr)
    for (unit_id, phase), events in sorted(history.events.items()):
        if (unit_id, phase) in history.problems:
            continue
        owner = owners[unit_id]
        changes, problems = seed_changes(owner, phase, events)
        for change in changes:
            try:
                if checkpoint_store.record_change(change, state_dir=state_dir, seed_outside_merge=seed_outside_merge):
                    applied.append(checkpoint_store.decode_record(checkpoint_store.fields(change["record"])))
            except (OSError, ValueError, KeyError, OverflowError, RuntimeError) as error:
                problems.append(str(error))
        for reason in problems:
            print(f"checkpoint seed: {owner.name} phase {phase}: {reason}", file=sys.stderr)
            failed = True
    count = 0
    if applied:
        store = (checkpoint_store.open_checkpoints(state_dir) if staff.is_owner()
                 else checkpoint_store.board_checkpoints())
        for problem in store.problems:
            print(f"checkpoint seed: {problem}", file=sys.stderr)
            failed = True
        stored = {record._replace(report=checkpoint_store.UnreportedCheckpoint()) for record in store.records}
        for record in applied:
            if record in stored:
                print(f"{record.unit} phase {record.phase}: {record.commit}")
                count += 1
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
