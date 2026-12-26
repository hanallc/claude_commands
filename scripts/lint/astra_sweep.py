"""Keep open Astra reviews and questions (List 6591)."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.lib import file_lock, removal_proof, unit_runs
from scripts.lib.showrunner_state import state_root

if TYPE_CHECKING:
    from scripts.production import staff

REASON = "old Astra review folder"
RULE = removal_proof.RemovalProof("astra-review", "astra-review-removal-proof.json", frozenset({REASON}))
# astra_review.run_folder used the UTC time and PID. The other two commands used mkdtemp.
NAME = re.compile(rb"(?:behavior|consultation)-[a-z0-9_]{8}|[0-9]{8}T[0-9]{6}Z-[1-9][0-9]*")
WAITING = "a review question awaits Nate's answer"


def saved_reviews(record: staff.StaffSnapshot) -> dict[Path, str]:
    """Read staff paths and pointers to reviews with open questions once per scan."""
    from scripts.direct import progress_history
    from scripts.production import behavior_check, behavior_review, staff

    saved = {row.run.path.resolve(): "a staff row names this run" for row in record.all_rows
             if isinstance(row.run, staff.OpenRun)}
    links = progress_history.recorded_dispatch_runs(row.id for row in record.all_rows)
    saved.update((link.directory, "a worker dispatch names this run") for link in links.values())
    checks = state_root() / "behavior_checks"
    try:
        files = list(checks.iterdir())
    except FileNotFoundError:
        if checks.is_symlink():
            raise
        return saved
    for pointer in files:
        match = re.fullmatch(r"([0-9a-f]{64})(?:[.]part-[0-9]+)?[.]run", pointer.name)
        if match and isinstance(behavior_check.read_record(match[1]), behavior_check.Waiting):
            saved[behavior_review.review_folder(pointer)] = WAITING
    return saved


def keep_reason(folder: Path, record: staff.StaffSnapshot) -> str:
    """Judge one idle folder. A completed reply alone cannot close a document job."""
    from scripts.astra import astra_review, astra_work
    from scripts.direct import pass_record, recorder_state
    from scripts.herdr import worker_panes
    from scripts.production import behavior_check, behavior_review, staff

    if folder.name[0].isdigit():
        _ = datetime.strptime(folder.name.partition("-")[0], "%Y%m%dT%H%M%SZ")
    if record.completeness is not staff.StaffCompleteness.COMPLETE:
        return "incomplete staff record"
    job_lock = folder / "document-job.lock"
    if file_lock.probe_existing_exclusive(job_lock) is file_lock.LockAvailability.HELD:
        return "a program holds the document job lock"
    if (folder / astra_work.JOB_FILE).exists(follow_symlinks=False):
        job = astra_work.read_document_job(folder)
        if job.brief.request_id != str(folder):
            return "the document job names a different folder"
        if isinstance(job.outcome, astra_work.JobStillRunning) or not job.outcome.accepted or not job.outcome.cleaned:
            return "the document job is open"
        if any(isinstance(row.job_binding, staff.DocumentJobBinding) and row.job_binding.job_id == job.id
               for row in record.all_rows):
            return "a staff row names the document job"
    elif job_lock.exists(follow_symlinks=False):
        return "the document job has no record"
    if behavior_review.reviewer_running(folder) or astra_review.consultation_active(folder):
        return "the reviewer is running"
    key_file = folder / "review-key"
    if key_file.exists(follow_symlinks=False):
        key = key_file.read_text(encoding="ascii").strip()
        lock = behavior_check.record_path(key).with_suffix(".lock")
        if file_lock.probe_existing_exclusive(lock) is file_lock.LockAvailability.HELD:
            return "a program holds the review dispatch lock"
        if isinstance(behavior_check.read_record(key), behavior_check.Waiting):
            return WAITING
    state = folder / unit_runs.STATE_FILE
    if state.exists(follow_symlinks=False):
        fields = recorder_state.read_state(state)
        owner = unit_runs.recorded_run_owner(fields, record)
        if unit_runs.OWNER_FIELD in fields and isinstance(owner, unit_runs.RunOwnerUnrecorded):
            return "the review owner cannot be read"
        if isinstance(owner, staff.StaffRow) and worker_panes.worker_passes(folder, record, read=lambda _: fields):
            return "a staff worker uses this review"
        if any(slot.get("status") == "active" for slot in pass_record.pass_slots(fields).values()):
            return "the review pass is active"
    return ""
