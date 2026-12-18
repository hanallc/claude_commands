"""Read and write local checkpoint files."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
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
    gate_seen: float | None = None
    gate_active: bool = False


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
    gate_seen, gate_active = fields.get("gate_seen"), fields.get("gate_active", False)
    if not isinstance(gate_active, bool):
        raise ValueError("invalid checkpoint gate state")
    if path != checkpoint_path(path.parent.parent, checkpoint.unit_id, checkpoint.phase, checkpoint.commit):
        raise ValueError("checkpoint does not match its path")
    return checkpoint._replace(seen_tick=tick, reported=None if reported is None else finite_timestamp(reported),
                               gate_seen=None if gate_seen is None else finite_timestamp(gate_seen),
                               gate_active=gate_active)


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


def save(state_dir: Path, checkpoint: Checkpoint) -> bool:
    path = checkpoint_path(state_dir, checkpoint.unit_id, checkpoint.phase, checkpoint.commit)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path.parent):
        previous = _read(path)
        if previous is not None:
            old_key = previous.time, previous.event_id
            new_key = checkpoint.time, checkpoint.event_id
            if old_key > new_key or (old_key == new_key and previous.repository == checkpoint.repository):
                return False
            if old_key == new_key:
                checkpoint = checkpoint._replace(seen_tick=previous.seen_tick)
            checkpoint = checkpoint._replace(reported=previous.reported, gate_seen=previous.gate_seen,
                                             gate_active=previous.gate_active)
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
        if previous is not None and previous.event_id == event.get("event_id"):
            try:
                replacement = latest()
            except (*CHECKPOINT_ERRORS, RuntimeError):
                path.unlink()
                raise
            if replacement is None:
                path.unlink()
            else:
                write_text_atomic(path, _encode(replacement._replace(
                    reported=previous.reported, gate_seen=previous.gate_seen, gate_active=previous.gate_active)))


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


def is_commit(checkout: Path, commit: str, *, strict: bool = False, timeout: float | None = None) -> bool:
    try:
        result = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet", "--end-of-options",
                                 f"{commit}^{{commit}}"], capture_output=True, text=True, check=False, timeout=timeout,
                                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"} if strict else None)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(f"{checkout}: Git rev-parse exceeded its deadline") from error
    if strict and (result.returncode not in (0, 1) or result.stderr):
        raise ValueError(f"{checkout}: {result.stderr.strip() or 'cannot read the checkpoint commit'}")
    return result.returncode == 0 and result.stdout.strip() == commit


def phase_checkout_override(session_dir: Path, phase: str, *, strict: bool = False,
                            timeout: float | None = None) -> Path | None:
    from scripts.direct import phase_reservation
    from scripts.lib import git_files

    directory = phase_reservation.phase_directory(session_dir, phase)
    baseline_path = directory / phase_reservation.BASELINE_FILE
    try:
        checkout = phase_reservation.phase_worktree_override(directory)
        if checkout is None or not checkout.is_dir() or not baseline_path.is_file():
            return None
        baseline = phase_reservation.read_baseline_file(baseline_path)
        _ = git_files.at(checkout.resolve())
    except (FileNotFoundError, git_files.NotACheckout, git_files.MissingReferencedGitDirectory):
        return None
    except (OSError, UnicodeError, git_files.GitFilesError):
        if strict:
            raise
        return None
    return checkout if baseline is not None and COMMIT.fullmatch(baseline) and is_commit(
        checkout, baseline, strict=strict, timeout=timeout) else None


class MissingCheckpointWorktree(ValueError):
    """No saved worktree remains for the checkpoint."""


def event_repository(event: dict[str, object], start: dict[str, object], *,
                     session_dir: Path | None = None, phase_working_dir: str = "",
                     seed_git_seconds: float | None = None) -> Path:
    from scripts.direct import pass_record
    from scripts.lib import git_files, unit_runs
    from scripts.worktree.worktree_records import resolve_saved_path

    for_seed = seed_git_seconds is not None
    saved = pass_record.string(event.get("checkpoint_repository"))
    if saved and Path(saved).is_absolute():
        repository = resolve_saved_path(Path(saved))
        if for_seed:
            try:
                repository = repository.resolve(strict=True)
            except FileNotFoundError as error:
                raise MissingCheckpointWorktree(repository) from error
        return repository
    commit = _text(event, "checkpoint_commit")
    phase = _text(event, "phase_id")
    if not COMMIT.fullmatch(commit):
        raise ValueError("invalid checkpoint commit")
    folders = (pass_record.string(event.get("working_dir")), phase_working_dir,
               pass_record.string(start.get("working_dir")))
    checked: set[Path] = set()
    found: list[Path] = []

    def check(checkout: Path) -> Path | None:
        if checkout in checked:
            return None
        checked.add(checkout)
        if for_seed:
            try:
                _ = checkout.stat()
                repository = git_files.locate(checkout).common_dir
            except (FileNotFoundError, git_files.NotACheckout, git_files.MissingReferencedGitDirectory):
                return None
            found.append(repository)
            return repository if is_commit(checkout, commit, strict=True, timeout=seed_git_seconds) else None
        return git_files.locate(checkout).common_dir if is_commit(checkout, commit) else None

    for folder in folders:
        if Path(folder).is_absolute() and (repository := check(resolve_saved_path(Path(folder)))) is not None:
            return repository

    saved_run = Path(pass_record.string(event.get("session_dir")) or pass_record.string(start.get("session_dir")))
    run_id = pass_record.string(event.get("run_id")) or pass_record.string(start.get("run_id"))
    if session_dir is not None:
        runs = (session_dir,)
    elif saved_run.is_absolute():
        runs = (saved_run,)
    elif run_id and Path(run_id).name == run_id and run_id not in (".", ".."):
        runs = tuple(root / run_id for root in unit_runs.run_roots())
    else:
        runs = ()
    for run in runs:
        if (checkout := phase_checkout_override(run, phase, strict=for_seed, timeout=seed_git_seconds)) is not None:
            if (repository := check(checkout)) is not None:
                return repository
    if for_seed:
        if found:
            return found[0]
        raise MissingCheckpointWorktree(f"no saved worktree for checkpoint {commit}")
    raise ValueError(f"cannot find checkpoint {commit} in the saved worktree")


class HistoryCheckpoints(NamedTuple):
    records: list[Checkpoint]
    problems: list[str]
    skipped: int


def history_checkpoints(selection: tuple[str, str, str] | None = None, *,
                        seed_git_seconds: float | None = None,
                        verified: dict[tuple[str, str], Checkpoint] | None = None) -> HistoryCheckpoints:
    from scripts.direct import pass_record, plan_history
    from scripts.lib import unit_runs

    candidates: dict[tuple[str, str, str], Checkpoint] = {}
    newest_only = seed_git_seconds is not None or verified is not None
    newest: dict[tuple[str, str], tuple[float, str]] = {}
    drops: dict[tuple[str, str], float] = {}
    problems: list[str] = []
    skipped = 0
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
        phase_folders = {pass_record.string(event.get("phase_instance_id")):
                         pass_record.string(event.get("working_dir"))
                         for event in history.events if event.get("event_type") == "phase_started"}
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
                if newest_only:
                    # A missing checkout still excludes older checkpoints of this phase.
                    order = finite_timestamp(event["timestamp_epoch"]), _text(event, "event_id")
                    newest[unit, phase] = max(order, newest.get((unit, phase), order))
                if verified is None:
                    phase_folder = phase_folders.get(pass_record.string(event.get("phase_instance_id")), "")
                    repository = event_repository(event, start, phase_working_dir=phase_folder,
                                                  seed_git_seconds=seed_git_seconds)
                    record = from_event(unit, event, repository)
                else:
                    candidate = verified.get((unit, pass_record.string(event.get("event_id"))))
                    if candidate is None or from_event(unit, event, candidate.repository) != candidate:
                        continue
                    record = candidate
                key = unit, phase, record.commit
                previous = candidates.get(key)
                if previous is None or (record.time, record.event_id) > (previous.time, previous.event_id):
                    candidates[key] = record
            except MissingCheckpointWorktree:
                skipped += 1
            except (*CHECKPOINT_ERRORS, RuntimeError) as error:
                problems.append(f"{path}: {error}")
    records: list[Checkpoint] = []
    for record in candidates.values():
        phase_key = record.unit_id, record.phase
        drop = drops.get(phase_key)
        if drop is not None and record.time <= drop:
            continue
        if newest_only and (record.time, record.event_id) != newest[phase_key]:
            continue
        records.append(record)
    return HistoryCheckpoints(records, problems, skipped)


def latest_checkpoint(unit: str, phase: str, commit: str) -> Checkpoint | None:
    checkpoints, problems, _ = history_checkpoints((unit, phase, commit))
    if problems:
        raise ValueError(". ".join(problems))
    return next(iter(checkpoints), None)


def save_seed(state_dir: Path, records: list[Checkpoint]) -> tuple[int, list[str]]:
    """Create missing files and remove new files for events that no longer qualify."""
    if not records:
        return 0, []
    folder = state_dir / "checkpoints"
    folder.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    created: dict[Checkpoint, Path] = {}
    for row in records:
        try:
            path = checkpoint_path(state_dir, row.unit_id, row.phase, row.commit)
            with _locked(folder):
                if _read(path) is None and create_text_atomic(path, _encode(row)):
                    created[row] = path
        except CHECKPOINT_ERRORS as error:
            problems.append(f"{row.unit_id} phase {row.phase}: {error}")
    if not created:
        return 0, problems

    # The recorder saves a void or drop before it changes the checkpoint file.
    try:
        current, history_problems, _ = history_checkpoints(verified={(row.unit_id, row.event_id): row for row in created})
        problems.extend(history_problems)
    except (*CHECKPOINT_ERRORS, RuntimeError) as error:
        current = []
        problems.append(str(error))
    stale = created.keys() - set(current)
    for row in stale:
        try:
            path = created[row]
            with _locked(folder):
                saved = _read(path)
                if saved is not None and saved.event_id == row.event_id:
                    path.unlink()
        except CHECKPOINT_ERRORS as error:
            problems.append(f"{row.unit_id} phase {row.phase}: {error}")
    return len(created) - len(stale), problems
