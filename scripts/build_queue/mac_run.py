"""Hold the repository claim for a mac-linux run."""
from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import Enum
import os
from pathlib import Path
import time
from uuid import uuid4

from scripts.agents import worker_lifecycle
from scripts.build_queue.admission_jobs import GateJobNotRecorded, StepJob
from scripts.lib import cancellation, conf, process_start
from scripts.mac_test import claim_state, mac_test
from scripts.production.gate_routes import SuiteMode


class MacRunRefused(Exception):
    """The Mac refused the repository claim before the run started."""


class ReleaseClaimOnError(Enum):
    RELEASE = "release"


@contextmanager
def held(repo: Path, target: str, work: SuiteMode | StepJob,
         gate_job: StepJob | GateJobNotRecorded, *,
         keep_claim_on_error: Callable[[BaseException], bool] | ReleaseClaimOnError = ReleaseClaimOnError.RELEASE,
         ) -> Generator[claim_state.ClaimIdentity]:
    """Hold the Mac repository claim until the guest run ends, and give its identity."""
    if isinstance(work, StepJob):
        step = work.step
    else:
        step = gate_job.step if isinstance(gate_job, StepJob) else work.value
    with repository_claim(repo, target, f"mac-linux {step}", mac_test.MacClaimKind.GUEST,
                          keep_claim_on_error=keep_claim_on_error) as identity:
        yield identity


@contextmanager
def repository_claim(repo: Path, target: str, what: str,
                     kind: mac_test.MacClaimKind, *,
                     keep_claim_on_error: Callable[[BaseException], bool] | ReleaseClaimOnError = ReleaseClaimOnError.RELEASE,
                     ) -> Generator[claim_state.ClaimIdentity]:
    """Hold the Mac claim for the checkout's repository until the block ends, and give its identity."""
    try:
        paths = claim_state.state_paths(target)
    except (OSError, ValueError) as error:
        raise MacRunRefused(str(error)) from error
    if paths.platform != "macos":
        raise MacRunRefused(f"{target} is not a Mac claim target")
    worktree = str(repo.resolve())
    repository = claim_state.mac_repository_identity(worktree)
    if isinstance(repository, claim_state.WholeMacScope):
        raise MacRunRefused(f"{repo} has no repository for the Mac claim")
    repository = repository.claim_repository()
    if not isinstance(repository, claim_state.MacRepositoryIdentity):
        raise MacRunRefused(f"{repo} has no history key for the Mac claim")
    scope = claim_state.RepositoryScope(repository.mirror_name, repository.key)
    prefix = mac_test.MAC_LINUX_CLAIM_ID_PREFIX if kind is mac_test.MacClaimKind.GUEST else ""
    identity = claim_state.ClaimIdentity(prefix + uuid4().hex, uuid4().hex, uuid4().hex)
    session = claim_state.submitting_session(claim_state.CALLING_SESSION)
    args = mac_test.CliArguments()
    args.pid, args.target, args.worktree = os.getpid(), target, worktree
    args.what = what
    start = process_start.process_start(args.pid)
    if not isinstance(start, process_start.Started):
        raise MacRunRefused(f"cannot claim: process {args.pid} is not running")
    owner = claim_state.ClaimProcessOwner(args.pid, start.start)
    args.claim_id, args.episode, args.attempt = identity.claim_id, identity.episode, identity.attempt
    acquired = False
    try:
        try:
            # A cancellation signal can end the lock wait, and it waits while the claim is made.
            with claim_state.locked(paths.lock), cancellation.defer_cleanup_signals():
                attempt = mac_test.claim_once(args, paths, scope, session=session,
                                              mac_kind=kind, mac_repository=repository)
                acquired = isinstance(attempt, mac_test.ClaimFinished) and attempt.status == 0
        except (OSError, ValueError) as error:
            raise MacRunRefused(str(error)) from error
        if isinstance(attempt, mac_test.ClaimBusy):
            raise MacRunRefused(f"{target} is busy with {attempt.holder['what']}")
        if isinstance(attempt, mac_test.ClaimHeldByCopy):
            raise MacRunRefused(f"{target} is busy with {attempt.holders[0]['what']}")
        if isinstance(attempt, mac_test.ClaimDenied):
            raise MacRunRefused(attempt.reason)
        if not acquired:
            raise MacRunRefused(f"{target} needs cleanup before the run can start")
        yield identity
    except BaseException as error:
        if acquired and (keep_claim_on_error is ReleaseClaimOnError.RELEASE or not keep_claim_on_error(error)):
            try:
                _release(paths, owner, identity)
            except BaseException as release_error:
                error.add_note(f"Mac claim release failed: {release_error}")
        raise
    else:
        _release(paths, owner, identity)


def claim_held(target: str, claim_id: str, pid: int, start: str) -> bool:
    """Tell whether the process holds the exact repository claim.

    Each claim file is written whole, so the read takes no lock.
    """
    return any(claim.record["claim_id"] == claim_id and claim.record["pid"] == pid
               and claim.record["proc_start"] == start
               for claim in claim_state.read_claims(claim_state.state_paths(target)))


def _release(paths: claim_state.StatePaths, owner: claim_state.ClaimProcessOwner,
             identity: claim_state.ClaimIdentity) -> None:
    # Cancellation signals wait during the release, so the stop limit bounds its lock waits.
    stop_seconds = conf.read_or_repository(
        "build_admission", missing_keys_from_repository=True).number("program_stop_seconds")
    deadline = claim_state.ClaimReleaseDeadline(time.monotonic() + stop_seconds)
    with cancellation.defer_cleanup_signals():
        try:
            released = mac_test.release_exact_claims(paths, owner.pid, identity, "", expected_owner=owner,
                                                     release_deadline=deadline)
        except worker_lifecycle.OperationDeadlineExpired as error:
            raise RuntimeError(f"{paths.target}: {mac_test.CLAIM_RELEASE_DEADLINE_EXPIRED}") from error
        if isinstance(released, mac_test.ClaimReleaseRefused):
            raise RuntimeError(released.reason)
        if released.count != 1:
            raise RuntimeError(f"{paths.target} did not release the exact repository claim")
