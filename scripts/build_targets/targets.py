#!/usr/bin/env python3
"""Read configured build targets and their recorded holds and runs."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.build_targets import target_config
from scripts.build_targets.target_config import (
    AnyEligibleTarget as AnyEligibleTarget,
    LocalRequired as LocalRequired,
    Routing as Routing,
    ANY_ELIGIBLE_TARGET as ANY_ELIGIBLE_TARGET,
    EligibleTarget as EligibleTarget,
    ExcludedTarget as ExcludedTarget,
    ConfigError as ConfigError,
    LocalTarget as LocalTarget,
    Platform as Platform,
    SshTarget as SshTarget,
    Target as Target,
    read_targets as read_targets,
)
from scripts.mac_test import eligibility
from scripts.production import hold_words


if TYPE_CHECKING:
    from scripts.mac_test import mac_test


@dataclass(frozen=True)
class ExpiresAt:
    when: datetime


@dataclass(frozen=True)
class ReleaseEstimated:
    when: datetime


@dataclass(frozen=True)
class ReleaseOverdue:
    when: datetime


@dataclass(frozen=True)
class UntilReleased:
    pass


@dataclass(frozen=True)
class ExpiryNotRecorded:
    pass


@dataclass(frozen=True)
class AwaitingBlockRemoval:
    """A block remains enforced after its requested expiry."""
    requested_expiry: datetime | ExpiryNotRecorded = ExpiryNotRecorded()


HoldEnd = ExpiresAt | ReleaseEstimated | ReleaseOverdue | UntilReleased | AwaitingBlockRemoval


@dataclass(frozen=True)
class IdleSince:
    """The claim watcher has seen the Mac idle since this time."""

    when: datetime


@dataclass(frozen=True)
class NotSeenIdle:
    """The claim watcher has not seen the Mac idle during this claim."""


ClaimIdle = IdleSince | NotSeenIdle
NOT_SEEN_IDLE = NotSeenIdle()


@dataclass(frozen=True)
class HolderSession:
    """The Claude session recorded by the claim or hold."""

    session_id: str


@dataclass(frozen=True)
class NoHolderSession:
    """The claim or hold did not record a Claude session."""


NO_HOLDER_SESSION = NoHolderSession()


@dataclass(frozen=True)
class KeptClaim:
    """A remote claim kept for cleanup. Its owner process ended, and it holds no work."""

    what: str
    repository: str
    since: datetime
    holder_session: HolderSession | NoHolderSession = NO_HOLDER_SESSION


@dataclass(frozen=True)
class Free:
    kept_claims: tuple[KeptClaim, ...] = ()


@dataclass(frozen=True)
class RunningJob:
    """One live Mac claim: a job for one repository, or for the whole Mac."""

    what: str
    since: datetime
    idle: ClaimIdle
    holder_session: HolderSession | NoHolderSession = NO_HOLDER_SESSION


@dataclass(frozen=True)
class Running:
    """Every live Mac claim that holds work, oldest first, and the claims kept for cleanup."""

    jobs: tuple[RunningJob, ...]
    kept_claims: tuple[KeptClaim, ...] = ()


@dataclass(frozen=True)
class StartNotRecorded:
    pass


@dataclass(frozen=True)
class Held:
    """A natedev hold or a Mac block, and the Mac claims kept for cleanup while it lasts."""

    holder: str
    reason: str
    since: datetime | StartNotRecorded
    end: HoldEnd
    holder_session: HolderSession | NoHolderSession = NO_HOLDER_SESSION
    kept_claims: tuple[KeptClaim, ...] = ()
    words: hold_words.HoldWords | hold_words.WordsNotRecorded = hold_words.WordsNotRecorded()
    waiting: str = ""


@dataclass(frozen=True)
class SwitchedOff:
    """The Mac switch stops new work."""


@dataclass(frozen=True)
class Unreachable:
    reason: str


@dataclass(frozen=True)
class StateUnreadable:
    reason: str


TargetState = Free | Running | Held | SwitchedOff | Unreachable | StateUnreadable


@dataclass(frozen=True)
class TargetSnapshot:
    target: Target
    states: tuple[TargetState, ...]
    claims: tuple[mac_test.HeldClaim, ...]
    backoff: eligibility.BackoffState


def linux_command_eligibility(target: Target, repo_root: Path) -> EligibleTarget | ExcludedTarget:
    if isinstance(target, LocalTarget):
        return eligibility.local_command_eligibility(target, repo_root)
    if target.name == "cargo-aws":
        return ExcludedTarget(target, "This target requires a direct cargo-liner nextest run")
    return EligibleTarget(target)


def target_eligibility(
    repo_root: Path, package: str, routing: Routing
) -> tuple[EligibleTarget | ExcludedTarget, ...]:
    """Keep configured order while excluding Mac targets the test cannot use."""
    configured = read_targets()
    if all(target.platform == "linux" for target in configured):
        return tuple(linux_command_eligibility(target, repo_root) for target in configured)
    return mac_policy_eligibility(repo_root, package, routing, configured)


def mac_policy_eligibility(
    repo_root: Path, package: str, routing: Routing, configured: tuple[Target, ...]
) -> tuple[EligibleTarget | ExcludedTarget, ...]:
    """Read repository policy when a configured target uses macOS."""
    results: list[EligibleTarget | ExcludedTarget] = []
    repository = eligibility.repository_identity(repo_root)
    registry = target_config.read_registry()
    for target in configured:
        if isinstance(target, LocalTarget) or target.platform == "linux":
            results.append(linux_command_eligibility(target, repo_root))
        elif isinstance(routing, LocalRequired):
            results.append(ExcludedTarget(target, routing.reason))
        elif not target_config.target_enabled(registry, target.name):
            results.append(ExcludedTarget(target, "off"))
        elif (isinstance(repository, eligibility.UnknownRepository)
              or isinstance(target_config.lane_limit(registry, target.name, repository.policy_name), target_config.ClosedLane)):
            results.append(ExcludedTarget(target, "repo"))
        else:
            config = eligibility.read_target_settings(target.settings)
            policy = eligibility.linux_only_policy(config, repository, repo_root, package, kind="")
            results.append(ExcludedTarget(target, policy.reason) if isinstance(policy, eligibility.IneligibleMacStep)
                           else EligibleTarget(target))
    return tuple(results)


def utc_now() -> datetime:

    return datetime.now(timezone.utc)


def running_job(claim: mac_test.HeldClaim) -> RunningJob:
    from scripts.mac_test import mac_test

    record = claim.record
    since = mac_test.aware_timestamp(record["since"], claim.path, "since")
    holder = holder_session(record)
    if "idle_since" not in record:
        return RunningJob(record["what"], since, NOT_SEEN_IDLE, holder)
    idle = mac_test.aware_timestamp(record["idle_since"], claim.path, "idle_since")
    return RunningJob(record["what"], since, IdleSince(idle), holder)


def holder_session(record: mac_test.RunRecord) -> HolderSession | NoHolderSession:
    session_id = record.get("holder_session", "")
    return HolderSession(session_id) if session_id else NO_HOLDER_SESSION


def kept_claim(claim: mac_test.HeldClaim) -> KeptClaim:
    from scripts.mac_test import mac_test

    record = claim.record
    repository = claim.scope.name if isinstance(claim.scope, mac_test.RepositoryScope) else Path(record["worktree"]).name
    return KeptClaim(record["what"], repository, mac_test.aware_timestamp(record["since"], claim.path, "since"),
                     holder_session(record))


def kept_claim_text(kept: KeptClaim, owner: str, zone: tzinfo) -> str:
    """Name a kept claim with its owner and start: the holder session name when known, else the repository."""
    return f"kept for cleanup: {owner or kept.repository} {kept.what} since {kept_since_text(kept.since, zone)}"


def kept_since_text(since: datetime, zone: tzinfo) -> str:
    """A kept claim can stay for days, so a start before today shows its date."""
    from scripts.lib.user_zone import shown_time

    return (clock(since, zone) if since.astimezone(zone).date() == utc_now().astimezone(zone).date()
            else shown_time(since, zone, labeled=True))


def status_claims(target: SshTarget, claims: tuple[mac_test.HeldClaim, ...]) -> tuple[mac_test.HeldClaim, ...]:
    """The claims that status names under the target.

    A guest claim is in the Mac claim folder (eligibility.MAC_LINUX_CLAIM_TARGET), but status names it under mac-linux.
    """
    from scripts.mac_test import mac_test

    if target.name == eligibility.MAC_LINUX_TARGET:
        guest = mac_test.read_claims(mac_test.state_paths(eligibility.MAC_LINUX_CLAIM_TARGET))
        return (*claims, *(claim for claim in guest if mac_test.claim_kind(claim.record) is mac_test.MacClaimKind.GUEST))
    return tuple(claim for claim in claims if mac_test.claim_kind(claim.record) is not mac_test.MacClaimKind.GUEST)


def local_hold_state() -> TargetState:
    return local_hold_states()[0]


def local_hold_states() -> tuple[TargetState, ...]:
    """Read the local hold without importing remote claim readers."""
    from scripts.build_hold import build_hold

    return hold_states(build_hold.holder_directory())


def hold_states(directory: Path, kept: tuple[KeptClaim, ...] = ()) -> tuple[TargetState, ...]:
    from scripts.build_hold import build_hold

    try:
        holds = build_hold.home_holds(directory)
        if not holds.in_force:
            return (Free(),)
        now = utc_now()
        return tuple(Held(holder.name, holder.purpose,
            holder.since if holder.start_recorded else StartNotRecorded(),
            (ReleaseOverdue(holder.release.at) if build_hold.release_overdue(holder.release, now)
             else ReleaseEstimated(holder.release.at))
            if isinstance(holder.release, build_hold.KnownReleaseEta) else UntilReleased(),
            HolderSession(build_hold.holder_session(holder.key)), kept, holder.words) for holder in holds.in_force)
    except build_hold.ReleaseRecordReadError as error:
        return (StateUnreadable(build_hold.release_record_error_line(error)),)
    except (OSError, UnicodeError, ConfigError) as error:
        return (StateUnreadable(str(error)),)


def ssh_target_state(target: SshTarget) -> TargetState:
    return ssh_target_snapshot(target).states[0]


def ssh_target_snapshot(target: SshTarget) -> TargetSnapshot:
    """Read remote claim, block and backoff records once, without probing the target."""
    from scripts.build_hold import build_hold
    from scripts.build_hold.shared_state_defaults import target_directory
    from scripts.mac_test import mac_test

    claims: tuple[mac_test.HeldClaim, ...] = ()
    backoff: eligibility.BackoffState = eligibility.NO_BACKOFF

    def snapshot(state: TargetState) -> TargetSnapshot:
        return TargetSnapshot(target, (state,), claims, backoff)

    try:
        if target.platform == "macos" and target_config.live_machine_switched_off(target.name):
            return snapshot(SwitchedOff())
        paths = mac_test.state_paths(target.name)
        claims = tuple(mac_test.read_claims(paths))
        block = mac_test.read_claim_block(paths)
        now = utc_now().timestamp()
        backoff = eligibility.read_backoff(now, target.name, strict=True)
        shown = status_claims(target, claims)
        kept = tuple(kept_claim(claim) for claim in shown if mac_test.run_is_kept(claim.record))
        holds = hold_states(target_directory(target.name) / "holders", kept)
        if not isinstance(holds[0], Free):
            return TargetSnapshot(target, holds, claims, backoff)
        if not isinstance(block, mac_test.NoMacBlock):
            block_end = ExpiresAt(block.expires) if block.expires > utc_now() else AwaitingBlockRemoval(block.expires)
            session = (HolderSession(block.delivery.name)
                       if isinstance(block.delivery, mac_test.RecordedSession) else NO_HOLDER_SESSION)
            return snapshot(Held(mac_test.holder_name(block.holder), block.reason, block.since, block_end, session, kept,
                                 words=block.words, waiting=mac_test.kept_run_wait(block)
                                 if isinstance(block, mac_test.PendingMacBlock) else ""))
        if isinstance(eligibility.read_failed_probe(paths.directory, now), eligibility.FailedProbe):
            return snapshot(Unreachable("failed probe"))
        jobs = tuple(running_job(claim) for claim in shown if mac_test.run_holds_work(claim.record))
        if jobs:
            return snapshot(Running(jobs, kept))
        if isinstance(backoff, eligibility.UnreadableBackoff):
            return snapshot(StateUnreadable("retry backoff: " + backoff.reason))
        if isinstance(backoff, eligibility.ActiveBackoff):
            return snapshot(Unreachable("retry backoff"))
        return snapshot(Free(kept))
    except build_hold.ReleaseRecordReadError as error:
        return snapshot(StateUnreadable(build_hold.release_record_error_line(error)))
    except (OSError, UnicodeError, mac_test.StateReadError, ConfigError) as error:
        return snapshot(StateUnreadable(str(error)))


def target_snapshots() -> tuple[TargetSnapshot, ...]:
    """Read coordination evidence once for one page reading."""
    return tuple(TargetSnapshot(target, local_hold_states(), (), eligibility.NO_BACKOFF)
                 if isinstance(target, LocalTarget) else ssh_target_snapshot(target)
                 for target in read_targets())


def start_text(since: datetime | StartNotRecorded, zone: tzinfo) -> str:
    """Name a hold's recorded start, or say that none was recorded."""
    return "start not recorded" if isinstance(since, StartNotRecorded) else "since " + clock(since, zone)


def end_text(end: HoldEnd, zone: tzinfo) -> str:
    """Name a fixed expiry, an estimated release, an open hold or an expired block."""
    if isinstance(end, ExpiresAt):
        return "until " + clock(end.when, zone)
    if isinstance(end, ReleaseEstimated):
        return "expected release " + clock(end.when, zone)
    if isinstance(end, ReleaseOverdue):
        return "release overdue since " + clock(end.when, zone)
    if isinstance(end, AwaitingBlockRemoval):
        expiry = end.requested_expiry
        return "awaiting unblock" + (f"; requested expiry was {clock(expiry, zone)}" if isinstance(expiry, datetime) else "")
    return "until released"


def clock(instant: datetime, zone: tzinfo) -> str:
    return instant.astimezone(zone).strftime("%H:%M %Z")


def target_state(target: Target) -> TargetState:
    """Read state without probing a host or changing coordination files."""
    if isinstance(target, LocalTarget):
        return local_hold_state()
    return ssh_target_state(target)
