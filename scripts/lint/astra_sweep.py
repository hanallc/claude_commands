"""Keep open Astra reviews and questions (List 6591)."""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.herdr import herdr_types
from scripts.lib import file_lock, git_files, removal_proof, unit_runs
from scripts.lib.showrunner_state import state_root

if TYPE_CHECKING:
    from scripts.production import staff

REASON = "old Astra review folder"
RULE = removal_proof.RemovalProof("astra-review", "astra-review-removal-proof.json", frozenset({REASON}))
# astra_review.run_folder used the UTC time and PID. The other two commands used mkdtemp.
STAMP = rb"[0-9]{8}T[0-9]{6}Z-[1-9][0-9]{0,6}"
PREFIX = rb"(?:behavior|consultation)-"
SUFFIX = rb"[a-z0-9_]{8}"
NAME = re.compile(PREFIX + SUFFIX + b"|" + STAMP)
WAITING = "a review question awaits Nate's answer"


@dataclass
class ReviewPointers:
    kept: dict[Path, str] = field(default_factory=dict)
    keys: dict[Path, set[str]] = field(default_factory=dict)
    fault: str = ""


def _regular(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError(f"{path} is not a regular file")
    return True


def saved_reviews(record: staff.StaffSnapshot, entries: Callable[[Path], list[Path]]) -> ReviewPointers:
    """Read the pointers once. An unreadable pointer can name any folder."""
    from scripts.agents import shutdown_record
    from scripts.astra import astra_work
    from scripts.direct import progress_history
    from scripts.production import behavior_review, staff

    saved = ReviewPointers()
    try:
        for row in record.all_rows:
            if isinstance(row.run, staff.OpenRun):
                saved.kept[row.run.path.resolve()] = "a staff row names this run"
            if isinstance(row.launch_folder, staff.SessionLaunchFolder):
                _, launch = shutdown_record.launch_folder(row, record)
                launch = launch.resolve()
                # The session can start in a folder inside the review.
                saved.kept.update(dict.fromkeys((launch, *launch.parents), "a staff session starts in this folder"))
        links = progress_history.recorded_dispatch_runs(row.id for row in record.all_rows)
        saved.kept.update((link.directory, "a worker dispatch names this run") for link in links.values())
        # retry_document_jobs reads these paths and can remove them. Only read them here.
        for pending in entries(astra_work.document_jobs_root() / "pending"):
            _ = _regular(pending)
            folder = Path(pending.read_text(encoding="utf-8").strip())
            if not folder.is_absolute():
                raise ValueError(f"{pending} has no absolute job path")
            saved.kept[folder] = "a pending document job names this folder"
        for pointer in entries(state_root() / "behavior_checks"):
            match = re.fullmatch(r"([0-9a-f]{64})(?:[.]part-[0-9]+)?[.]run", pointer.name)
            if match:
                try:
                    _ = _regular(pointer)
                    folder = behavior_review.review_folder(pointer)
                except (OSError, ValueError, RuntimeError) as error:
                    raise ValueError(f"{pointer}: {error}") from error
                saved.keys.setdefault(folder, set()).add(match[1])
    except (OSError, ValueError, RuntimeError, staff.StaffRefused) as error:
        saved.fault = " ".join(str(error).splitlines())
    return saved


def _waiting(key: str, record: staff.StaffSnapshot) -> bool:
    from scripts.production import behavior_check, behavior_review, update_registration
    from scripts.production.production_doc import Refusal
    from scripts.review_links import reply_proofs

    path = behavior_check.record_path(key)
    if _regular(path):
        return isinstance(behavior_check.read_record(key), behavior_check.Waiting)
    # recover_question also writes the recovered answer. The sweep only reads the question.
    route = behavior_review.question_route(key)
    if not _regular(route):
        return False
    owner = route.read_text(encoding="utf-8").partition("\n")[0]
    try:
        scope = update_registration.question_scope(owner, record)
        question = update_registration.keyed_question(scope, update_registration.QuestionStaff.for_record(record),
                                                      reply_proofs.StaffQuestionRequestKey(key))
    except (Refusal, update_registration.InputError, update_registration.RegistrationFailure) as error:
        raise ValueError(f"{route}: {error}") from error
    return question is not None and question.status != "closed"


def review_keys(folder: Path, saved: ReviewPointers) -> frozenset[str]:
    keys = set(saved.keys.get(folder, ()))
    key_file = folder / "review-key"
    if _regular(key_file):
        keys.add(key_file.read_text(encoding="ascii").strip())
    return frozenset(keys)


def lock_reason(folder: Path, keys: frozenset[str]) -> str:
    from scripts.production import behavior_check

    if file_lock.probe_existing_exclusive(folder / "document-job.lock") is file_lock.LockAvailability.HELD:
        return "a program holds the document job lock"
    for key in keys:
        lock = behavior_check.record_path(key).with_suffix(".lock")
        if file_lock.probe_existing_exclusive(lock) is file_lock.LockAvailability.HELD:
            return "a program holds the review dispatch lock"
    return ""


def inspect(entry: os.DirEntry[str], info: os.stat_result) -> str:
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)) or not os.access(entry.path, os.R_OK):
        return "a review entry cannot be read"
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        return "a review file has more than one hard link"
    if entry.name == "HEAD":
        parent = Path(entry.path).parent
        if parent.name != ".git" and git_files.is_git_directory(
                {"objects"} if (parent / "objects").is_dir() else set(),
                {"HEAD", "commondir"} if (parent / "commondir").is_file() else {"HEAD"}):
            return "the review contains a Git directory without a worktree"
    return ""


def folder_reason(folder: Path, identity: os.stat_result) -> str:
    if not NAME.fullmatch(os.fsencode(folder.name)):
        return "unknown Astra folder name"
    if not stat.S_ISDIR(identity.st_mode) or folder.resolve(strict=True) != folder:
        return "the review path is a link or not a folder"
    if folder.name[0].isdigit():
        _ = datetime.strptime(folder.name.partition("-")[0], "%Y%m%dT%H%M%SZ")
    return ""


def keep_reason(folder: Path, record: staff.StaffSnapshot, saved: ReviewPointers, keys: frozenset[str]) -> str:
    """Judge one idle folder. A completed reply alone cannot close a document job."""
    from scripts.agents import staff_record
    from scripts.astra import astra_review, astra_work
    from scripts.direct import pass_record, recorder_state
    from scripts.herdr import worker_panes
    from scripts.production import behavior_review, staff

    if saved.fault:
        return saved.fault
    if reason := saved.kept.get(folder):
        return reason
    if record.completeness is not staff.StaffCompleteness.COMPLETE:
        return "incomplete staff record"
    if reason := lock_reason(folder, keys):
        return reason
    if any(_waiting(key, record) for key in keys):
        return WAITING
    if _regular(folder / astra_work.JOB_FILE):
        job = astra_work.read_document_job(folder)
        if job.brief.request_id != str(folder):
            return "the document job names a different folder"
        if isinstance(job.outcome, astra_work.JobStillRunning) or not job.outcome.accepted or not job.outcome.cleaned:
            return "the document job is open"
        if any(isinstance(row.job_binding, staff.DocumentJobBinding) and row.job_binding.job_id == job.id
               for row in record.all_rows):
            return "a staff row names the document job"
    elif _regular(folder / "document-job.lock"):
        return "the document job has no record"
    try:
        if behavior_review.reviewer_running(folder) or astra_review.consultation_active(folder):
            return "the reviewer is running"
    except herdr_types.HerdrFailure as error:
        return f"the review pane cannot be checked: {error}"
    state = folder / unit_runs.STATE_FILE
    if _regular(state):
        fields = recorder_state.read_state(state)
        if unit_runs.OWNER_FIELD in fields and not staff_record.valid_staff_id(fields[unit_runs.OWNER_FIELD]):
            return "the review owner cannot be read"
        if pass_record.open_passes(fields):
            return "the review pass is open"
        # A review that broke off never gets an end record. An idle run without an open pass can go.
        if (isinstance(unit_runs.recorded_run_owner(fields, record), staff.StaffRow)
                and worker_panes.worker_passes(folder, record, read=lambda _: fields)):
            return "a staff worker uses this review"
    return ""
