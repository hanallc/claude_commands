"""Read and write local checkpoint files."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import NamedTuple, cast

from scripts.lib.atomic_file import create_text_atomic, write_text_atomic
from scripts.production.stall_watch_config import finite_timestamp

COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
CHECKPOINT_ERRORS = (OSError, ValueError, KeyError, OverflowError, RecursionError)


class Checkpoint(NamedTuple):
    unit_id: str
    phase: str
    commit: str
    time: float
    repository: Path
    event_id: str
    seen_tick: int | None = None
    reported: float | None = None
    unresolved: bool = False


def _text(fields: Mapping[str, object], key: str) -> str:
    value = fields[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {key}")
    return value


def from_event(unit_id: str, event: Mapping[str, object], repository: Path) -> Checkpoint:
    if not unit_id or not repository.is_absolute():
        raise ValueError("the unit or repository is missing")
    commit = _text(event, "checkpoint_commit")
    if not COMMIT.fullmatch(commit):
        raise ValueError("invalid checkpoint commit")
    return Checkpoint(unit_id, _text(event, "phase_id"), commit, finite_timestamp(event["timestamp_epoch"]),
                      repository, _text(event, "event_id"))


def _prefix(unit_id: str, phase: str) -> str:
    return hashlib.sha256(json.dumps([unit_id, phase]).encode()).hexdigest()


def checkpoint_path(state_dir: Path, unit_id: str, phase: str, commit: str) -> Path:
    if not COMMIT.fullmatch(commit):
        raise ValueError("invalid checkpoint commit")
    return state_dir / "checkpoints" / f"{_prefix(unit_id, phase)}-{commit}.json"


def _read(path: Path) -> Checkpoint | None:
    try:
        with open(path, encoding="utf-8",
                  opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("expected a regular file")
            item = cast(object, json.load(stream))
    except FileNotFoundError:
        return None
    if not isinstance(item, dict):
        raise ValueError("expected a JSON object")
    fields = cast(dict[str, object], item)
    checkpoint = from_event(_text(fields, "unit_id"),
                            {"phase_id": fields["phase"], "checkpoint_commit": fields["commit"],
                             "timestamp_epoch": fields["time"], "event_id": fields["event_id"]},
                            Path(_text(fields, "repository")))
    tick, reported = fields.get("seen_tick"), fields.get("reported")
    if tick is not None and type(tick) is not int:
        raise ValueError("invalid checkpoint tick")
    unresolved = fields.get("unresolved", False)
    if not isinstance(unresolved, bool):
        raise ValueError("invalid checkpoint repair state")
    if path != checkpoint_path(path.parent.parent, checkpoint.unit_id, checkpoint.phase, checkpoint.commit):
        raise ValueError("checkpoint does not match its path")
    return checkpoint._replace(seen_tick=tick, reported=None if reported is None else finite_timestamp(reported),
                               unresolved=unresolved)


def _encode(checkpoint: Checkpoint) -> str:
    return json.dumps({**checkpoint._asdict(), "repository": str(checkpoint.repository)}, allow_nan=False) + "\n"


@contextmanager
def _locked(folder: Path) -> Generator[None]:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def save(state_dir: Path, checkpoint: Checkpoint, *, only_if_absent: bool = False) -> bool:
    path = checkpoint_path(state_dir, checkpoint.unit_id, checkpoint.phase, checkpoint.commit)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path.parent):
        if only_if_absent:
            return False if path.exists() else create_text_atomic(path, _encode(checkpoint))
        previous = _read(path)
        if previous is not None:
            if previous.unresolved:
                if previous.event_id == checkpoint.event_id:
                    return False
            elif (previous.time, previous.event_id) >= (checkpoint.time, checkpoint.event_id):
                return False
            checkpoint = checkpoint._replace(reported=previous.reported)
        write_text_atomic(path, _encode(checkpoint))
        return True


def update(state_dir: Path, expected: Checkpoint, replacement: Checkpoint | None) -> bool:
    path = checkpoint_path(state_dir, expected.unit_id, expected.phase, expected.commit)
    with _locked(path.parent):
        if _read(path) != expected:
            return False
        if replacement is None:
            path.unlink()
        elif replacement != expected:
            write_text_atomic(path, _encode(replacement))
        return True


def replace_void(state_dir: Path, unit_id: str, event: Mapping[str, object],
                 latest: Callable[[], Checkpoint | None]) -> None:
    path = checkpoint_path(state_dir, unit_id, _text(event, "phase_id"), _text(event, "checkpoint_commit"))
    if not path.parent.exists():
        return
    with _locked(path.parent):
        previous = _read(path)
        if previous is not None and (previous.unresolved or previous.event_id == event.get("event_id")):
            try:
                replacement = latest()
            except (*CHECKPOINT_ERRORS, RuntimeError):
                if not previous.unresolved:
                    write_text_atomic(path, _encode(previous._replace(unresolved=True)))
                raise
            if replacement is None:
                path.unlink()
            else:
                write_text_atomic(path, _encode(replacement._replace(reported=previous.reported)))


def remove_phase(state_dir: Path, unit_id: str, event: Mapping[str, object]) -> None:
    phase = _text(event, "phase_id")
    dropped = finite_timestamp(event["timestamp_epoch"])
    folder = state_dir / "checkpoints"
    if not folder.exists():
        return
    problems: list[str] = []
    with _locked(folder):
        for path in folder.glob(f"{_prefix(unit_id, phase)}-*.json"):
            try:
                previous = _read(path)
                if previous is not None and previous.time <= dropped:
                    path.unlink()
            except CHECKPOINT_ERRORS as error:
                problems.append(f"{path}: {error}")
    if problems:
        raise ValueError(". ".join(problems))


def read_all(state_dir: Path) -> tuple[list[Checkpoint], list[str]]:
    checkpoints: list[Checkpoint] = []
    problems: list[str] = []
    try:
        paths = sorted((state_dir / "checkpoints").iterdir())
    except FileNotFoundError:
        return checkpoints, problems
    except OSError as error:
        return checkpoints, [str(error)]
    for path in paths:
        if path.suffix != ".json" or path.name.startswith("."):
            continue
        try:
            if (checkpoint := _read(path)) is not None:
                checkpoints.append(checkpoint)
        except CHECKPOINT_ERRORS as error:
            problems.append(f"{path}: {error}")
    return checkpoints, problems


def event_repository(event: dict[str, object], start: dict[str, object]) -> Path:
    from scripts.direct import pass_record
    from scripts.lib import git_files
    from scripts.worktree.worktree_records import resolve_saved_path

    saved = pass_record.string(event.get("checkpoint_repository"))
    if saved and Path(saved).is_absolute():
        return resolve_saved_path(Path(saved))
    folder = Path(pass_record.string(event.get("working_dir")) or pass_record.string(start.get("working_dir")))
    if not folder.is_absolute():
        raise ValueError("the checkpoint has no saved worktree")
    return git_files.locate(resolve_saved_path(folder)).common_dir


def history_checkpoints(selection: tuple[str, str, str] | None = None) -> tuple[list[Checkpoint], list[str]]:
    from scripts.direct import pass_record, plan_history
    from scripts.lib import unit_runs

    candidates: dict[tuple[str, str, str], Checkpoint] = {}
    drops: dict[tuple[str, str], float] = {}
    problems: list[str] = []
    folder = plan_history.history_root() / "runs"
    try:
        paths = sorted(folder.iterdir())
    except FileNotFoundError:
        paths = []
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        history = plan_history.read_run_history(path)
        start = (history.events[0] if history.events and history.events[0].get("event_type") == "run_started" else {})
        unit = pass_record.string(start.get(unit_runs.OWNER_FIELD))
        if selection is not None and unit and unit != selection[0]:
            continue
        if isinstance(history, plan_history.IncompleteRunHistory):
            problems.append(f"{path}: incomplete history")
            continue
        if not unit:
            continue
        for event in history.events:
            kind = event.get("event_type")
            if kind not in ("checkpoint", "phase_dropped"):
                continue
            try:
                phase = pass_record.string(event.get("phase_id"))
                if selection is not None and (phase != selection[1] or
                        kind == "checkpoint" and event.get("checkpoint_commit") != selection[2]):
                    continue
                if kind == "phase_dropped":
                    when = finite_timestamp(event["timestamp_epoch"])
                    drops[unit, phase] = max(when, drops.get((unit, phase), when))
                    continue
                record = from_event(unit, event, event_repository(event, start))
                key = unit, phase, record.commit
                previous = candidates.get(key)
                if previous is None or (record.time, record.event_id) > (previous.time, previous.event_id):
                    candidates[key] = record
            except (*CHECKPOINT_ERRORS, RuntimeError) as error:
                problems.append(f"{path}: {error}")
    return [record for record in candidates.values()
            if (drop := drops.get((record.unit_id, record.phase))) is None or record.time > drop], problems


def latest_checkpoint(unit: str, phase: str, commit: str) -> Checkpoint | None:
    checkpoints, problems = history_checkpoints((unit, phase, commit))
    if problems:
        raise ValueError(". ".join(problems))
    return next(iter(checkpoints), None)
