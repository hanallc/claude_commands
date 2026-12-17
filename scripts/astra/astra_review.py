#!/usr/bin/env python3
"""Ask gpt-6-astra to review one document.

Usage: astra_review.py [--run-directory <dir> --phase <id>] <document> [focus...]

The review uses the workers account with read-only access and xhigh reasoning.
A managed review publishes its worker before it submits the prompt.
The hook saves a managed reply under /tmp/claude/astra/.
Use --read <reply> --run-directory <run> after the hook reports completion.
A failed review exits 1. A missing document or refused admission exits 2.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import subprocess
import sys
import time
from tempfile import mkdtemp
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path
from threading import Lock
from typing import cast

from scripts.astra import astra_work, design_roles  # noqa: E402
from scripts.herdr import herdr, herdr_types, pane_launch, worker_panes
from scripts.lib import file_lock, unit_runs
from scripts.agents import remote
from scripts.production import staff, worker
from scripts.production.development_roles import (
    base_kind, document_job_admits, document_job_caller_kind, is_test_kind, live_document_jobs_enabled,
)
from scripts.direct import progress_history, recorder_state
from scripts.lib.atomic_file import write_text_atomic

MODEL = "gpt-6-astra"
REASONING = "xhigh"
INDEPENDENT_STAFF_OPEN = nullcontext()
# Lines of Codex's own output a failure prints.
ERROR_TAIL_LINES = 40
SCRIPTS = Path(__file__).resolve().parents[1]
# Tests use a stub accounts command.
ACCOUNTS_COMMAND = os.environ.get("ASTRA_REVIEW_ACCOUNTS") or ""


def accounts_command() -> list[str]:
    if ACCOUNTS_COMMAND:
        return [ACCOUNTS_COMMAND]
    return [str(SCRIPTS / "lib" / "py"), str(SCRIPTS / "accounts" / "accounts.py")]


def review_prompt(document: Path, focus: str) -> str:
    asked = f"\nThe caller asks you to focus on: {focus}\n" if focus else ""
    return f"""You are reviewing one document for the person or agent who asked: {document}
{asked}
Read the document in full. Read the files it names where they bear on what it claims, and check
those claims against them.

Review it for:
1. Clarity: could a reader who has not seen it before act on it?
2. Correctness: is what it says true of the code, files and facts it names?
3. Gaps: what does the work need that it leaves out?
4. Risks: what could go wrong if it is followed as written?
5. What you would change.

Judge correctness first, then simplicity, then speed, then polish.

Only read. Do not build, run tests, or change, create or delete any file.

Your final message is the review. Start with a short verdict paragraph. Then list findings, most
important first. Each finding names where it is (the section heading, or a file path with a line
number), what is wrong or missing, why it matters, and the change you would make."""


def review_assignment_prompt(folder: Path, document: Path, focus: str,
                             work: astra_work.PhaseWork | astra_work.StandaloneWork) -> str:
    assignment = astra_work.AstraWork("astra-reviewer", str(folder), str(document),
                                     datetime.now(timezone.utc).isoformat(), str(folder / "review.md"), work)
    return astra_work.header_line(assignment) + "\n" + review_prompt(document, focus)


def workers_label() -> str | subprocess.CompletedProcess[str]:
    """The workers account's label, or the failed lookup."""
    found = subprocess.run([*accounts_command(), "role", "workers"], capture_output=True, text=True, check=False)
    label = found.stdout.strip()
    return label if found.returncode == 0 and label else found


def run_folder() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = unit_runs.ASTRA_RUN_ROOT / f"{stamp}-{os.getpid()}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-ERROR_TAIL_LINES:])


def review_attempt_folder() -> Path:
    root = unit_runs.ASTRA_RUN_ROOT
    root.mkdir(parents=True, exist_ok=True)
    return Path(mkdtemp(prefix="behavior-", dir=root))


def consultation_active(run: Path) -> bool:
    try:
        session = (run / "consultation-session").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    client = herdr.Herdr(session)
    name = f"astra-reviewer-{run.name}"
    try:
        launches = pane_launch.read_strict(pane_launch.record_directory() / f"{session}.json")
        review_panes = {identity for identity, launch in launches.items()
                        if cast(Mapping[str, object], launch).get("name") == name}
        return any(isinstance(client.pane_activity(pane["pane_id"]), herdr.PaneRunning)
                   for pane in client.panes() if pane.get("label") == name or pane["pane_id"] in review_panes)
    except herdr_types.HerdrFailure as error:
        raise OSError(f"Cannot check the review pane in {session}: {error}") from error


def _managed_review(review: Path, log: Path, target: str, cwd: Path,
                    dispatch_lock: file_lock.ExclusiveLock | None) -> int:
    """Run one managed review through assign.sh."""
    run = log.parent
    name = f"astra-reviewer-{run.name}" if dispatch_lock is not None else f"astra-reviewer{os.getpid()}"
    if dispatch_lock is not None and target == "consultation-pane":
        write_text_atomic(run / "consultation-session", herdr.shared_session() + "\n", new_file_mode=0o600)
    environment = dict(os.environ)
    if target == "staff-worker":
        environment["UNIT_RUN_DIR"] = str(run.absolute())
    # Keep the lock until the launcher exits if its caller stops.
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run([
            "bash", str(SCRIPTS / "direct/assign.sh"), "--role", "review", "--operation", "astra-review",
            "--target", target, "--policy", "astra-reviewer",
            "--new-worker", name, "--session-dir", str(run), "--cwd", str(cwd),
            "--prompt", str(run / "prompt.md"), "--reply-file", str(review.resolve()), "--log", str(run / "turn.log"),
            "--model", MODEL, "--effort", REASONING,
        ], stdout=output, stderr=subprocess.STDOUT, env=environment, text=True, check=False,
            pass_fds=() if dispatch_lock is None else (dispatch_lock.descriptor,))
    if result.returncode == 0 and log.read_text(encoding="utf-8").splitlines()[-1:] == ["submitted"]:
        return worker.DispatchSubmission.SUBMITTED
    return result.returncode


class ReviewCaller(Enum):
    UNREAD = auto()
    UNREGISTERED = auto()


@dataclass(frozen=True)
class ReviewCallerReadFailed:
    error: OSError | ValueError | staff.StaffRefused


def read_review_caller() -> staff.StaffRow | ReviewCaller | ReviewCallerReadFailed:
    try:
        manager = staff.runtime_id()
        caller = staff.snapshot().by_current_session(manager) if manager else None
    except (OSError, ValueError, staff.StaffRefused) as error:
        return ReviewCallerReadFailed(error)
    return caller if caller is not None else ReviewCaller.UNREGISTERED


def fresh_review_route(caller: staff.StaffRow | ReviewCaller | ReviewCallerReadFailed) -> staff.StaffRow | None:
    if isinstance(caller, staff.StaffRow) and document_job_admits(caller.kind):
        return caller
    return None


def read_cutover_review_caller() -> staff.StaffRow | ReviewCaller | ReviewCallerReadFailed:
    """Check local test membership before reading the live setting."""
    try:
        native = staff.runtime_id()
        local = staff.local_snapshot().by_current_session(native) if native else None
    except (OSError, ValueError, staff.StaffRefused):
        local = None
    if local is not None and is_test_kind(local.kind) and document_job_caller_kind(local.kind):
        return local
    return read_review_caller() if live_document_jobs_enabled() else ReviewCaller.UNREAD


def fresh_review(folder: Path, prompt: str, cwd: Path, caller: staff.StaffRow,
                 *, documents: tuple[Path, ...] = ()) -> int | None:
    """Start the explicit read-only Astra profile and report its receipt folder."""
    from scripts.production import document_job

    revisions = tuple(astra_work.job_input_revision(cwd, folder, str(document)) for document in documents)
    brief = astra_work.DocumentBrief(caller.id, str(folder), "reviewer", "", str(cwd), prompt, revisions, ())
    identity = astra_work.document_job_id(caller.id, str(folder))
    try:
        _ = staff.reserve_document_job_host(caller, identity, brief.digest, remote.local_machine())
    except staff.DocumentJobsClosed:
        return None
    print(f"Review run {folder}", flush=True)
    job = document_job.open_document_job(folder, brief, caller, explicit_astra=True)
    if isinstance(job.outcome, astra_work.DocumentJobOutcome):
        return document_job.outcome_exit_code(job.outcome.status)
    return worker.DispatchSubmission.SUBMITTED


def retry_review(run: Path) -> int:
    from scripts.production import document_job

    root = unit_runs.ASTRA_RUN_ROOT.resolve()
    if run.parent != root:
        raise ValueError("The retry folder is outside the consultation root. "
                         + "Run `/astra_review --retry <run folder>` with the folder shown at submission.")
    try:
        job = astra_work.read_document_job(run)
    except FileNotFoundError:
        raise ValueError("The retry folder has no saved review job. "
                         + "Run `/astra_review --retry <run folder>` with the folder shown at submission.") from None
    if (job.brief.role != "reviewer" or job.brief.request_id != str(run) or job.brief.profile_name
            or job.profile.family != "codex" or job.profile.effort != REASONING):
        raise ValueError("This folder does not hold an explicit Astra review. "
                         + "Run `/astra_review --retry <run folder>` with the folder shown at submission.")
    caller = document_job.verified_document_job_caller(staff.snapshot(), staff.runtime_id())
    if caller.id != job.brief.caller:
        raise ValueError("This review belongs to a different caller. Run `/astra_review --retry <run folder>` from its caller session.")
    if isinstance(job.outcome, astra_work.JobStillRunning) and not isinstance(job.launch, astra_work.JobLaunchProved):
        if isinstance(job.launch, astra_work.JobLaunchNotStarted):
            settings = document_job.explicit_astra_review_settings()
            if (job.profile.family, job.profile.model, job.profile.effort, job.profile.service_tier) != settings:
                raise ValueError("The saved profile does not match the explicit Astra review profile. "
                                 + "Run `/astra_review <document path>` to start a review with the current profile.")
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


def run_review(review: Path, prompt: str, log: Path, *, cwd: Path | None = None,
               dispatch_lock: file_lock.ExclusiveLock | None = None,
               staff_open_lock: Lock | nullcontext[None] = INDEPENDENT_STAFF_OPEN,
               prepare_evidence: Callable[[], PreparedReviewEvidence] | None = None,
               caller: staff.StaffRow | ReviewCaller | ReviewCallerReadFailed = ReviewCaller.UNREAD,
               allow_fresh: bool = True) -> int:
    """Run each review through its explicit assign.sh target."""
    if caller is ReviewCaller.UNREAD:
        caller = read_review_caller()
    if isinstance(caller, ReviewCallerReadFailed):
        raise caller.error
    if allow_fresh and (route := fresh_review_route(caller)) is not None:
        folder = log.parent.resolve()
        inputs = (folder / "tests.json", folder / "code.diff", *sorted((folder / "diffs").glob("*")))
        documents = tuple(path for path in inputs if path.is_file()) if dispatch_lock is not None else ()
        fresh_prompt = prompt
        if prepare_evidence is not None:
            evidence = prepare_evidence()
            fresh_prompt = evidence.prompt
            documents += evidence.documents
        result = fresh_review(folder, fresh_prompt, (cwd or Path.cwd()).resolve(), route, documents=documents)
        if result is not None:
            return result
    target = "consultation-pane"
    if (isinstance(caller, staff.StaffRow) and base_kind(caller.kind) in ("unit", "showrunner")
            and isinstance(worker_panes.enrolled_worker_owner(caller), worker_panes.OrdinaryWorkerOwner)):
        target = "staff-worker"
    write_text_atomic(log.parent / "prompt.md", prompt)
    # Staff assign returns after submission. Consultation assign waits for the reply.
    with staff_open_lock if target == "staff-worker" else nullcontext():
        return _managed_review(review, log, target, cwd if cwd is not None else Path.cwd(), dispatch_lock)


submitted_review = design_roles.submitted_review


def read_review(reply: Path, run: Path) -> int:
    """Read a saved review reply with a matching DONE."""
    if (run / astra_work.JOB_FILE).is_file():
        from scripts.production import document_job

        job = astra_work.read_document_job(run)
        if reply != run / "review.md" or not isinstance(job.outcome, astra_work.DocumentJobOutcome):
            print("astra_review: the review pass is not completed", file=sys.stderr)
            return 1
        print(job.outcome.reply.strip())
        return document_job.outcome_exit_code(job.outcome.status)
    result = progress_history.read_completed_reply(run, reply)
    if isinstance(result, progress_history.NoValidatedDispatchReply):
        print("astra_review: the review pass is not completed", file=sys.stderr)
        return 1
    print(result.text.strip())
    print(f"\nSaved: {reply}")
    return 0


def held_review(design: design_roles.HeldDesign, focus: str, work: astra_work.PhaseWork | astra_work.StandaloneWork) -> int:
    reviewer = next(instance for instance in design.roles if instance.role == "reviewer")
    if not isinstance(reviewer.lifecycle, (design_roles.RoleOpen, design_roles.RolePausedForMove)):
        print(f"astra_review: held reviewer unavailable: {type(reviewer.lifecycle).__name__}", file=sys.stderr)
        return 1
    if isinstance(work, astra_work.PhaseWork):
        if (not isinstance(design.binding, design_roles.DesignBoundToPhase)
                or Path(design.binding.run_directory) != Path(work.run_directory)
                or design.binding.phase != work.phase_id):
            print("astra_review: held reviewer needs an idle rebind to the supplied phase", file=sys.stderr)
            return 1
    folder = design_roles.design_directory(design.placement.design_id)
    request = folder / f"review-request-{os.getpid()}-{time.time_ns()}.txt"
    try:
        if isinstance(work, astra_work.StandaloneWork) and isinstance(design.binding, design_roles.DesignBoundToPhase):
            _ = astra_work.phase_work(design.binding.run_directory, design.binding.phase)
        write_text_atomic(request, f"Review {design.document}.\nFocus: {focus}\n")
        submitted = design_roles.resume(design.placement.design_id + "/reviewer", request)
        submitted_review(submitted.reply, submitted.run)
        return 0
    except recorder_state.OldRecorderState as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"astra_review: held reviewer busy or unavailable: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 1
    finally:
        request.unlink(missing_ok=True)


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "--retry":
        try:
            return retry_review(Path(arguments[1]).expanduser().resolve())
        except (OSError, ValueError, KeyError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
            print(f"astra_review: {error}", file=sys.stderr)
            return 1
    if len(arguments) == 4 and arguments[0] == "--read" and arguments[2] == "--run-directory":
        try:
            return read_review(Path(arguments[1]).expanduser().resolve(), Path(arguments[3]).expanduser().resolve())
        except (OSError, ValueError, SystemExit) as error:
            print(f"astra_review: {error}", file=sys.stderr)
            return 1
    usage = "usage: astra_review.py [--run-directory <dir> --phase <id>] <document> [focus...]"
    if not arguments or arguments[0] in ("-h", "--help"):
        print(usage, file=sys.stderr)
        return 2
    options: dict[str, str] = {}
    while arguments and arguments[0].startswith("--"):
        option = arguments[0]
        if option not in ("--run-directory", "--phase") or option in options or len(arguments) < 2:
            print(f"astra_review: {usage}", file=sys.stderr)
            return 2
        options[option] = arguments[1]
        arguments = arguments[2:]
    if not arguments or (options and (set(options) != {"--run-directory", "--phase"} or not all(options.values()))):
        print(f"astra_review: supply --run-directory and --phase together; {usage}", file=sys.stderr)
        return 2
    try:
        work = astra_work.phase_work(options["--run-directory"], options["--phase"]) if options else astra_work.StandaloneWork()
    except recorder_state.OldRecorderState as error:
        print(error, file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"astra_review: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 2
    document = Path(arguments[0]).expanduser().resolve()
    if not document.is_file():
        print(f"astra_review: no document at {arguments[0]}", file=sys.stderr)
        return 2
    focus = " ".join(arguments[1:]).strip()
    caller = read_cutover_review_caller() if os.environ.get("HERDR_PANE_ID") else ReviewCaller.UNREAD
    if isinstance(caller, staff.StaffRow) and document_job_caller_kind(caller.kind):
        try:
            root = unit_runs.ASTRA_RUN_ROOT.resolve()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder = Path(mkdtemp(prefix="consultation-", dir=root))
            checkout = Path.cwd().resolve() if document.is_relative_to(Path.cwd().resolve()) else document.parent
            prompt = review_assignment_prompt(folder, document, focus, work)
            result = fresh_review(folder, prompt, checkout, caller, documents=(document,))
            if result is not None:
                return 0 if result is worker.DispatchSubmission.SUBMITTED else result
            folder.rmdir()
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
            print(f"astra_review: {error}", file=sys.stderr)
            return 1
    try:
        held = design_roles.held_document(document)
    except (OSError, ValueError) as error:
        print(f"astra_review: held reviewer unavailable: {error}", file=sys.stderr)
        return 1
    if isinstance(held, design_roles.HeldDesign):
        return held_review(held, focus, work)
    label = workers_label()
    if not isinstance(label, str):
        said = tail(label.stderr or label.stdout)
        print(f"astra_review: could not read the workers account (exit {label.returncode}):\n{said}", file=sys.stderr)
        return 1
    folder = run_folder()
    review = folder / "review.md"
    prompt = review_assignment_prompt(folder, document, focus, work)
    write_text_atomic(folder / "prompt.md", prompt)
    log = folder / "codex.log"
    returncode = run_review(review, prompt, log, caller=caller, allow_fresh=False)
    if returncode is worker.DispatchSubmission.SUBMITTED:
        submitted_review(review, folder)
        return 0
    written = review.read_text(encoding="utf-8").strip() if review.is_file() else ""
    if returncode != 0 or not written:
        why = f"exit {returncode}" if returncode != 0 else "no review was written"
        said = tail(log.read_text(encoding="utf-8"))
        print(f"astra_review: the {MODEL} review of {document} failed on workers account {label} ({why}).",
              f"Codex said:\n{said}", f"Log: {log}", sep="\n", file=sys.stderr)
        if written:
            print(f"Saved: {review}", file=sys.stderr)
        return 2 if returncode == 2 else 1
    print(f"# {MODEL} review of {document} (workers account {label})\n")
    print(written)
    print(f"\nSaved: {review}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
