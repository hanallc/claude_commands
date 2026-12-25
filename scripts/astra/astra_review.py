"""Run the Codex review of test changes for behavior_review.py.

A producer, showrunner or unit gets a document job. Another caller gets a consultation pane.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import cast

from scripts.agents import remote
from scripts.astra import astra_work
from scripts.herdr import herdr, herdr_types, pane_launch
from scripts.lib import file_lock, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff, worker
from scripts.production.development_roles import document_job_caller_kind

MODEL = "gpt-6-astra"
REASONING = "xhigh"
SCRIPTS = Path(__file__).resolve().parents[1]


def review_attempt_folder() -> Path:
    root = unit_runs.ASTRA_RUN_ROOT
    root.mkdir(parents=True, exist_ok=True)
    return Path(mkdtemp(prefix="behavior-", dir=root))


def reviewer_name(run: Path) -> str:
    return f"reviewer-{run.name}"


def consultation_active(run: Path) -> bool:
    try:
        session = (run / "consultation-session").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    client = herdr.Herdr(session)
    # A review that an earlier version started has the second name.
    names = (reviewer_name(run), f"astra-reviewer-{run.name}")
    try:
        launches = pane_launch.read_strict(pane_launch.record_directory() / f"{session}.json")
        review_panes = {identity for identity, launch in launches.items()
                        if cast(Mapping[str, object], launch).get("name") in names}
        return any(isinstance(client.pane_activity(pane["pane_id"]), herdr.PaneRunning)
                   for pane in client.panes() if pane.get("label") in names or pane["pane_id"] in review_panes)
    except herdr_types.HerdrFailure as error:
        raise OSError(f"Cannot check the review pane in {session}: {error}") from error


def _managed_review(review: Path, log: Path, cwd: Path, dispatch_lock: file_lock.ExclusiveLock) -> int:
    """Run one review in a consultation pane. Wait for the reply."""
    run = log.parent
    write_text_atomic(run / "consultation-session", herdr.shared_session() + "\n", new_file_mode=0o600)
    # Keep the lock until the launcher exits if its caller stops.
    with log.open("w", encoding="utf-8") as output:
        return subprocess.run([
            "bash", str(SCRIPTS / "direct/assign.sh"), "--role", "review", "--operation", "astra-review",
            "--target", "consultation-pane",
            "--new-worker", reviewer_name(run), "--session-dir", str(run), "--cwd", str(cwd),
            "--prompt", str(run / "prompt.md"), "--reply-file", str(review.resolve()), "--log", str(run / "turn.log"),
            "--model", MODEL, "--effort", REASONING,
        ], stdout=output, stderr=subprocess.STDOUT, env=dict(os.environ), text=True, check=False,
            pass_fds=(dispatch_lock.descriptor,)).returncode


def fresh_review(folder: Path, prompt: str, cwd: Path, caller: staff.StaffRow, documents: tuple[Path, ...]) -> int:
    """Start the document job of a behavior review and report its receipt folder."""
    from scripts.production import document_job

    inputs = dict.fromkeys(map(str, documents))
    revisions = tuple(astra_work.job_input_revision(cwd, folder, name) for name in inputs)
    brief = astra_work.DocumentBrief(caller.id, str(folder), "reviewer", "", str(cwd), prompt, revisions, ())
    identity = astra_work.document_job_id(caller.id, str(folder))
    profile = document_job.configured_job_profile(brief, caller, explicit_astra=True)
    _ = staff.reserve_document_job_host(caller, identity, brief.digest, remote.local_machine())
    print(f"Review run {folder}", flush=True)
    job = document_job.open_document_job(folder, brief, caller, explicit_astra=True, selected_profile=profile)
    if isinstance(job.outcome, astra_work.DocumentJobOutcome):
        return document_job.outcome_exit_code(job.outcome.status)
    return worker.DispatchSubmission.SUBMITTED


def retry_review(run: Path) -> int:
    from scripts.production import document_job

    root = unit_runs.ASTRA_RUN_ROOT.resolve()
    if run.parent != root:
        raise ValueError("The retry folder is outside the consultation root.")
    try:
        job = astra_work.read_document_job(run)
    except FileNotFoundError:
        raise ValueError("The retry folder has no saved review job.") from None
    if (job.brief.role != "reviewer" or job.brief.request_id != str(run) or job.brief.profile_name
            or job.profile.family != "codex" or job.profile.effort != REASONING):
        raise ValueError("This folder does not hold a behavior review.")
    caller = document_job.verified_document_job_caller(staff.snapshot(), staff.runtime_id())
    if caller.id != job.brief.caller:
        raise ValueError("This review belongs to a different caller. Repeat the behavior check from its caller session.")
    if isinstance(job.outcome, astra_work.JobStillRunning) and not isinstance(job.launch, astra_work.JobLaunchProved):
        if isinstance(job.launch, astra_work.JobLaunchNotStarted):
            document_job.require_explicit_profile(job.profile)
        job = (document_job.start_document_job(run, caller) if (run / "brief.md").is_file()
               else document_job.open_document_job(run, job.brief, caller, explicit_astra=True))
    if isinstance(job.outcome, astra_work.DocumentJobOutcome):
        if not job.outcome.cleaned or not job.outcome.accepted:
            try:
                _ = document_job.recover_document_job(run)
            except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure):
                pass
        print(job.outcome.reply.rstrip())
        return document_job.outcome_exit_code(job.outcome.status)
    print(f"Review pending in {run}.")
    return 0


@dataclass(frozen=True)
class PreparedReviewEvidence:
    prompt: str
    documents: tuple[Path, ...]


def run_review(review: Path, prompt: str, log: Path, *, cwd: Path, dispatch_lock: file_lock.ExclusiveLock,
               staff_open_lock: AbstractContextManager[object],
               prepare_evidence: Callable[[], PreparedReviewEvidence]) -> int:
    """Start a document job for a caller that can own one. Otherwise run a consultation pane."""
    manager = staff.runtime_id()
    caller = staff.snapshot().by_current_session(manager) if manager else None
    if caller is not None and document_job_caller_kind(caller.kind):
        folder = log.parent.resolve()
        inputs = (folder / "tests.json", folder / "code.diff", *sorted((folder / "diffs").glob("*")))
        documents = tuple(path for path in inputs if path.is_file())
        evidence = prepare_evidence()
        with staff_open_lock:
            return fresh_review(folder, evidence.prompt, cwd.resolve(), caller, documents + evidence.documents)
    write_text_atomic(log.parent / "prompt.md", prompt)
    return _managed_review(review, log, cwd, dispatch_lock)


if __name__ == "__main__":
    # A session that holds the old /astra_review text can still run this file.
    print("astra_review: this program starts no review. Use /reviewer <document>.", file=sys.stderr)
    raise SystemExit(2)
