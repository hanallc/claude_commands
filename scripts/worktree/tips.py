"""Record pushed tips and end the rounds they replace."""
from __future__ import annotations

import argparse
import json
import os
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cached_property, partial
from hashlib import sha256
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import cast
from urllib.parse import unquote

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

from scripts.agents import remote
from scripts.agents.detached_run_record import read_detached_record_if_present
from scripts.agents.worker_lifecycle import DETACHED_RUNS_DIR
from scripts.build_queue import admission_client, admission_protocol, admission_records
from scripts.buildlog import store
from scripts.lib import build_folders, conf, file_lock, git_files, origin_deletion, step_report, user_zone
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.lib.process_failure import failure_detail
from scripts.message import send_budget, send_result, session_send
from scripts.production import development_roles, session_staff
from scripts.production import checkpoint_gate, duty_alert, land_queue, land_runs, merge_checkpoint, producer_map, production_doc
from scripts.production import retired_units, staff
from scripts.worktree import worktree_records, worktrees


COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
NAME_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
WAITS_FOR_USE = "waits for its use to end"


class Refused(ValueError):
    """The command cannot safely continue."""


class TipKind(StrEnum):
    HASH = "hash"
    RUN = "run"
    BATCH = "batch"
    REPLACED = "replaced"


class TipState(StrEnum):
    PUSHED = "pushed"
    WAITING = WAITS_FOR_USE
    DELETED = "deleted"


@dataclass(frozen=True)
class Tip:
    """Record the origin tip and the unit that can end it."""

    branch: str
    commit: str
    unit: str
    staff_id: str
    item: str
    round: int
    kind: TipKind
    use_id: str | None
    pushed_at: str
    origin: str
    state: TipState = TipState.PUSHED
    deleted_at: datetime | None = None

    @property
    def reported_line(self) -> str:
        return f"{self.branch} {self.commit}"

    @classmethod
    def read(cls, data: object) -> Tip:
        if not isinstance(data, dict):
            raise Refused("expected a tip row")
        row = cast(dict[str, object], data)
        strings = ("branch", "commit", "unit", "staff_id", "item", "kind", "use_id",
                   "pushed_at", "origin", "state", "deleted_at")
        if any(not isinstance(row.get(key), str) for key in strings) or type(row.get("round")) is not int:
            raise Refused("invalid tip row")
        branch, commit, unit, staff_id, item, kind, use_id, pushed_at, origin, state, deleted_at = (
            cast(str, row[key]) for key in strings
        )
        number = cast(int, row["round"])
        deletion_time = datetime.fromisoformat(deleted_at) if deleted_at else None
        tip = cls(branch, commit, unit, staff_id, item, number, TipKind(kind), use_id or None, pushed_at, origin,
                  TipState(state), deletion_time)
        if (not branch or not COMMIT.fullmatch(commit) or not unit or not staff_id or not origin
                or number < 0 or bool(number) != bool(item)
                or (tip.state is TipState.DELETED) != (tip.deleted_at is not None)
                or (tip.kind in (TipKind.RUN, TipKind.BATCH)) != (tip.use_id is not None)
                or datetime.fromisoformat(pushed_at).tzinfo is None
                or (deletion_time is not None and deletion_time.tzinfo is None)):
            raise Refused("invalid tip row")
        return tip

    def ledger_row(self) -> dict[str, object]:
        return {**asdict(self), "use_id": self.use_id or "",
                "deleted_at": self.deleted_at.isoformat() if self.deleted_at is not None else ""}


@dataclass(frozen=True)
class TipLedger:
    """Keep appends and replacement decisions in order for this origin."""

    path: Path
    deleted_age: timedelta

    @classmethod
    def for_origin(cls, origin: Origin) -> TipLedger:
        settings = conf.read_or_repository("branch_tips")
        root = Path(settings.text("root")).expanduser()
        if not root.is_absolute():
            raise Refused("branch_tips root must be an absolute path")
        digest = sha256(origin.key.encode()).hexdigest()
        return cls(root / f"{digest}.jsonl", timedelta(days=settings.whole("deleted_days")))

    @contextmanager
    def locked(self) -> Generator[list[Tip]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(self.path.with_name(self.path.name + ".lock")):
            try:
                lines = self.path.read_bytes().splitlines(keepends=True)
            except FileNotFoundError:
                lines = []
            rows = [Tip.read(cast(object, json.loads(line))) for line in lines if line.endswith(b"\n")]
            yield rows

    def retain(self, rows: list[Tip], now: datetime) -> list[Tip]:
        cutoff = now - self.deleted_age
        return [row for row in rows if row.deleted_at is None or row.deleted_at > cutoff]

    def save(self, rows: list[Tip], now: datetime) -> None:
        write_text_atomic(self.path, "".join(json.dumps(row.ledger_row()) + "\n" for row in self.retain(rows, now)))

    @property
    def reported_path(self) -> Path:
        """The branches of ended runs that a producer already knows, one `branch commit` line for each."""
        return self.path.with_suffix(".reported")


def git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repository), *arguments],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False,
        timeout=build_folders.repository_git_timeout(), pass_fds=staff.operation_fds(),
    )


def good(result: subprocess.CompletedProcess[str]) -> str:
    if result.returncode:
        raise Refused(failure_detail(result))
    return result.stdout.rstrip("\n")


def branch_name(unit: str, item: str, number: int) -> str:
    """Name a round of one unit's item."""
    if not NAME_WORD.fullmatch(unit) or not NAME_WORD.fullmatch(item):
        raise Refused("the unit and item must be short names")
    return f"{unit}-{item}-r{number}"


def caller_unit() -> staff.StaffRow:
    identity = staff.caller_identity()
    owner = staff.local_snapshot().owner_of(identity) if identity else None
    if owner is None or owner.kind != "unit":
        raise Refused("the calling session has no unit staff row")
    return owner


def item_name(repository: Path, supplied: str) -> str:
    record = worktree_records.checkout_record(repository)
    if record is None:
        if not supplied:
            raise Refused("give --item outside a recorded phase worktree")
        return supplied
    if not isinstance(record.layout, worktree_records.RecordedWorktreeOutput):
        raise Refused("the worktree record has no phase short name")
    if supplied and supplied != record.layout.short_name:
        raise Refused(f"--item differs from the worktree record ({record.layout.short_name})")
    return record.layout.short_name


@dataclass(frozen=True)
class Origin:
    """Keep the Git destination and the key that identifies it in the ledger."""

    push_url: str
    key: str


def origin_key(url: str) -> str:
    """Resolve local paths. Keep the URL that Git resolved for a remote origin."""
    if url.startswith("file://"):
        # Git uses the decoded path after the authority for a file URL.
        _, slash, path = url.removeprefix("file://").partition("/")
        url = unquote(slash + path, errors="strict")
    if Path(url).is_absolute():
        return str(Path(url).resolve())
    if ":" not in url:
        raise Refused("a local origin URL must be an absolute path")
    return url


def read_origin(repository: Path) -> Origin:
    read_urls = good(git(repository, "remote", "get-url", "--all", "origin")).splitlines()
    push_urls = worktrees.origin_push_urls(repository)
    if len(read_urls) != 1 or len(push_urls) != 1:
        raise Refused("origin must have one URL for reads and pushes")
    url = push_urls[0]
    key = origin_key(url)
    if origin_key(read_urls[0]) != key:
        raise Refused("origin must name the same repository for reads and pushes")
    if good(git(repository, "ls-remote", "--get-url", "--", url)) != url:
        raise Refused("Git rewrites the origin URL")
    return Origin(url, key)


def branch_ref(repository: Path, branch: str) -> str:
    ref = f"refs/heads/{branch}"
    _ = good(git(repository, "check-ref-format", ref))
    return ref


def protection(repository: Path, branch: str, ref: str) -> str:
    return (production_doc.origin_ref_protection(ref)
            or worktrees.branch_keep_reason(repository, branch, staff.authority_snapshot()))


def create_tip(repository: Path, tip: Tip, ref: str, origin: Origin, *, recover: bool) -> None:
    """Create the ref or recover an unrecorded push at the same commit."""
    result = origin_deletion.create_branch(partial(git, repository), origin.push_url, ref, tip.commit)
    output = good(result)
    target = f"{tip.commit}:{ref}"
    for line in output.splitlines():
        flag, _, fields = line.partition("\t")
        if fields.partition("\t")[0] != target:
            continue
        if flag == "*":
            return
        # Git reports an unchanged ref when its commit already matches the push.
        if flag == "=" and recover:
            if reason := protection(repository, tip.branch, ref):
                raise Refused(f"{tip.branch}: {reason}")
            return
    raise Refused(f"origin did not create {tip.branch}")


def queue_use(unit: str) -> str:
    """Keep tips for runs of this unit and runs with no recorded unit."""
    try:
        reading = admission_client.view()
    except (OSError, ValueError, admission_protocol.AdmissionUnavailable) as error:
        return f"cannot read the admission view: {error}"
    relevant_units = ("", unit)
    if any(step.unit in relevant_units for step in reading.view.waiting):
        return "a waiting queue run has no recorded commit"
    if isinstance(reading, admission_protocol.CloudQueueRead) and any(
            row.identity.unit in relevant_units for row in reading.cloud):
        return "a cloud queue run has no recorded commit"
    if any(step.unit in relevant_units and step.step != "service"
           and not isinstance(step.measured, admission_records.CompilerServiceMemory)
           for step in reading.view.running):
        return "a running queue step has no recorded commit"
    return ""


def batch_use(checkout: git_files.Checkout, commit: str) -> str:
    """Check saved batches in the same Git common directory."""
    try:
        use = merge_checkpoint.saved_batch_use(checkout, commit)
    except merge_checkpoint.UnreadableBatchRecord as error:
        return str(error)
    if isinstance(use, merge_checkpoint.SavedBatchUsesTip):
        return f"a batch resume record may use this tip ({use.path})"
    return ""


def copy_leases(repository: Path, origin: str) -> Iterable[build_folders.HeldFolderLease]:
    names = {build_folders.repo_word(repository)}
    # A local origin can change to a symlink after a copy starts.
    if Path(origin).is_absolute():
        names.add(build_folders.build_repository_name(Path(origin).name.removesuffix(".git")))
    return build_folders.held_folder_leases(repositories=names)


def copy_use(leases: Iterable[build_folders.HeldFolderLease], commit: str) -> str:
    for lease in leases:
        if isinstance(lease, build_folders.UnknownFolderLease):
            return f"cannot read the copy lease at {lease.path}: {lease.reason}"
        if lease.commit == commit:
            return f"numbered copy {lease.path} holds the commit"
    return ""


@dataclass
class TipChecks:
    """Share reads within one list. Each deletion starts fresh checks."""
    repository: Path
    origin: Origin
    listing: bool = False
    uses: dict[str, str] = field(default_factory=dict, init=False)
    read_failure: str = field(default="", init=False)

    @cached_property
    def checkout(self) -> git_files.Checkout:
        return git_files.at(self.repository)

    @cached_property
    def protections(self) -> dict[str, str]:
        try:
            return list_protections(self.repository, self.origin)
        except CHECK_ERRORS as error:
            return {"": f"cannot read branch protections: {error}"}

    @cached_property
    def leases(self) -> Iterable[build_folders.HeldFolderLease]:
        leases = copy_leases(self.repository, self.origin.key)
        return tuple(leases) if self.listing else leases

    @cached_property
    def running(self) -> set[str]:
        if not self.listing:
            return set(land_runs.running_lands())
        # Never clean stale records or treat unreadable records as absent.
        try:
            files = list(land_runs.lands_dir().iterdir())
        except FileNotFoundError:
            return set()
        commits: set[str] = set()
        for path in files:
            if path.suffix != ".json":
                continue
            record = land_runs._read_land(path)  # pyright: ignore[reportPrivateUsage]
            if record is None:
                raise Refused(f"cannot read checkpoint {path}")
            owner = process_start(record["pid"])
            if isinstance(owner, Unreadable):
                raise Refused(f"cannot check checkpoint {path}: {owner.reason}")
            if owner == Started(record["start"]):
                commits.update(record["commits"])
        return commits

    @cached_property
    def queued(self) -> dict[str, land_queue.Place] | land_queue.NoLine:
        if not self.listing:
            return land_queue.places()
        # places() treats an unreadable queue as empty. The list must keep these branches.
        items = land_queue.read_items()
        if isinstance(items, land_queue.NoLine):
            return items
        places: dict[str, land_queue.Place] = {}
        for number, item in enumerate(items, 1):
            if not isinstance(cast(object, item["commits"]), list) or not isinstance(cast(object, item["label"]), str):
                raise Refused("invalid checkpoint queue")
            place = land_queue.Place(number, item["label"], item["label"])
            for commit in item["commits"]:
                if not isinstance(cast(object, commit), str) or not commit:
                    raise Refused("invalid checkpoint commit")
                _ = places.setdefault(commit, place)
            if batch := item["batch"]:
                entries = land_queue.batch_commits(batch, require_all=True)
                if not entries:
                    raise Refused(f"cannot read queued batch {batch}")
                for entry in entries:
                    _ = places.setdefault(entry.commit, place)
        return places

    def live_use(self, commit: str, queue_unit: str | None) -> str:
        if reason := copy_use(self.leases, commit):
            return reason
        if land_runs.holds(self.running, commit):
            return "a running checkpoint names the commit"
        places = self.queued
        if not isinstance(places, land_queue.NoLine) and (place := land_queue.place_of(places, commit)):
            return f"queued checkpoint {place.label} names the commit"
        return batch_use(self.checkout, commit) or (queue_use(queue_unit) if queue_unit is not None else "")

    def answer(self, branch: str, commit: str, queue_unit: str | None) -> tuple[str, str]:
        """A protected recorded tip keeps its state. A live use makes it wait."""
        if self.listing:
            if branch.startswith("release-"):
                return "release", ""
            if branch in self.protections:
                return "stays", self.protections[branch]
        elif reason := protection(self.repository, branch, f"refs/heads/{branch}"):
            raise Refused(reason)
        if commit not in self.uses and not self.read_failure:
            try:
                self.uses[commit] = self.live_use(commit, queue_unit)
            except CHECK_ERRORS as error:
                if not self.listing:
                    raise
                self.read_failure = f"cannot check live use: {error}"
        reason = self.uses.get(commit, self.read_failure)
        if self.listing and not reason:
            reason = self.protections.get("", "")
        return ("stays" if reason else "can go"), reason


def end_tip(repository: Path, origin: Origin, tip: Tip, now: datetime, *, queue_unit: str | None, keeper: str) -> Tip:
    """End a recorded tip if its branch and uses still allow it.

    A tip that the keeper commit does not contain gets a hidden copy in Git before its branch goes.
    """
    try:
        ref = branch_ref(repository, tip.branch)
        observed = origin_deletion.exact_tip(partial(git, repository), ref, origin.push_url)
        if not observed:
            return replace(tip, state=TipState.DELETED, deleted_at=now)
        if observed != tip.commit:
            raise Refused("the origin tip changed")
        _, reason = TipChecks(repository, origin).answer(tip.branch, tip.commit, queue_unit)
        if reason:
            step_report.report("branch", "kept", f"{tip.branch}: {WAITS_FOR_USE}: {' '.join(reason.splitlines())}")
            return replace(tip, state=TipState.WAITING)
        if not (kept := contains(repository, keeper, tip.commit)):
            worktrees.save_discard_tips(repository, tip.branch, (tip.commit,), origin.push_url)
        result = origin_deletion.delete(repository, "origin", ref, tip.commit, expected_push_url=origin.push_url)
        if isinstance(result, origin_deletion.Kept):
            raise Refused(result.reason)
        if isinstance(result, origin_deletion.Deleted):
            step_report.report("branch", "deleted", f"origin/{tip.branch}")
            if not kept:
                step_report.report("branch", "saved", worktrees.restore_line(tip.branch, tip.commit))
        return replace(tip, state=TipState.DELETED, deleted_at=now)
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused, production_doc.Refusal,
            worktree_records.Refused, checkpoint_gate.Stop) as error:
        step_report.report("branch", "kept", f"{tip.branch}: {' '.join(str(error).splitlines())}")
        return tip


def contains(repository: Path, keeper: str, commit: str) -> bool:
    """Tell if the history of the keeper holds the commit; a missing object reads as not held."""
    return not git(repository, "merge-base", "--is-ancestor", commit, keeper).returncode


def origin_main(repository: Path, origin: Origin) -> str:
    main_tip = origin_deletion.exact_tip(partial(git, repository), "refs/heads/main", origin.push_url)
    if not main_tip:
        raise Refused("origin has no main branch")
    return main_tip


def end_landed(repository: Path, ledger: TipLedger, origin: Origin, main_tip: str) -> None:
    """End each recorded tip whose commit is on origin main.

    Main holds the commit, so a queue run can still read it: the queue check stays out.
    The deletions run outside the ledger lock, so a unit push does not wait for them.
    """
    with ledger.locked() as rows:
        landed = [tip for tip in rows if tip.state is not TipState.DELETED and contains(repository, main_tip, tip.commit)]
    now = datetime.now(UTC)
    ended = {tip: end_tip(repository, origin, tip, now, queue_unit=None, keeper=main_tip) for tip in landed}
    with ledger.locked() as rows:
        # A row that changed since the first read keeps its newer state.
        ledger.save([ended.get(row, row) for row in rows], now)


@dataclass(frozen=True)
class EndedRun:
    """A branch that stays after its run ended, because main does not hold each of its commits."""

    tip: Tip
    ended_at: datetime
    missing: int

    @property
    def end(self) -> str:
        return self.ended_at.astimezone(user_zone.user_zone()).strftime("%b %d %H:%M %Z")


def run_end(tip: Tip, members: staff.StaffSnapshot) -> datetime | None:
    """Read the end of the run of a tip. A run that still runs, or a record that cannot be read, gives None."""
    path = Path(tip.use_id or "")
    if not path.is_absolute():
        owner = members.by_id(staff.StaffId(tip.staff_id))
        if owner is None or not isinstance(owner.run, staff.OpenRun):
            return None
        path = Path(owner.run.path) / DETACHED_RUNS_DIR / f"{tip.use_id}.json"
    try:
        record = read_detached_record_if_present(path)
        if record is None or record["status"] != "finished":
            return None
        return datetime.fromisoformat(record.get("finished_at", ""))
    except (OSError, ValueError, SystemExit):
        return None


def ended_run(repository: Path, origin: Origin, tip: Tip, main_tip: str, members: staff.StaffSnapshot) -> EndedRun | None:
    """Give the ended run of a tip whose branch still has commits that main does not hold."""
    ended_at = run_end(tip, members)
    if ended_at is None or contains(repository, main_tip, tip.commit):
        return None
    if origin_deletion.exact_tip(partial(git, repository), branch_ref(repository, tip.branch), origin.push_url) != tip.commit:
        return None
    return EndedRun(tip, ended_at, int(good(git(repository, "rev-list", "--count", f"{main_tip}..{tip.commit}"))))


def ended_runs_message(runs: Sequence[EndedRun]) -> str:
    if len(runs) == 1:
        run, = runs
        missing = "1 of its commits is" if run.missing == 1 else f"{run.missing} of its commits are"
        return (f"The run of branch {run.tip.branch} (unit {run.tip.unit}, item {run.tip.item}) ended {run.end}. "
                + f"{missing} not on main. The branch stays. Decide with the showrunner of {run.tip.unit}: "
                + "bring the commits to main, or give up the branch. "
                + "The tool deletes the branch when each commit is on main.")
    return "\n".join((
        f"The runs of {len(runs)} branches ended, and some of their commits are not on main. The branches stay.",
        *(f"- {run.tip.branch}: unit {run.tip.unit}, item {run.tip.item}, run ended {run.end}, "
          + f"{run.missing} commit{'' if run.missing == 1 else 's'} not on main" for run in runs),
        "Decide with the showrunner of each unit: bring the commits to main, or give up the branch. "
        + "The tool deletes a branch when each of its commits is on main."))


def send_ended_runs(recipient: duty_alert.Recipient, runs: Sequence[EndedRun]) -> None:
    """Send one message about all these branches. A message that nobody has is an error."""
    key = "ended-runs:" + sha256("\n".join(run.tip.reported_line for run in runs).encode()).hexdigest()
    result = subprocess.run(
        session_send.send_argv("--to", recipient.address, "--from", "tips", "--text", recipient.message(ended_runs_message(runs)),
                               "--key", key, "--once-per-key", urgent=False),
        capture_output=True, text=True, check=False, timeout=send_budget.seconds())
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    # The sender delivers a queued message later.
    queued = isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome == "queued"
    if not queued and not send_result.handed_over(result.returncode, result.stdout, accept_skipped=True):
        raise Refused(f"the report about {len(runs)} branch{'' if len(runs) == 1 else 'es'} was not sent: {failure_detail(result)}")


def read_reported(path: Path) -> set[str]:
    try:
        return set(path.read_text(encoding="utf-8").splitlines())
    except FileNotFoundError:
        return set()
    except UnicodeDecodeError as error:
        raise Refused(f"{path}: {error}") from error


def report_ended_runs(repository: Path, ledger: TipLedger, origin: Origin, main_tip: str) -> None:
    """Report each branch of an ended run to the producer of its unit. Delete nothing."""
    path = ledger.reported_path
    with file_lock.exclusive(path.with_name(path.name + ".lock")):
        with ledger.locked() as rows:
            tips = [row for row in rows if row.kind is TipKind.RUN and row.state is not TipState.DELETED]
        if not tips:
            path.unlink(missing_ok=True)
            return
        known = read_reported(path) & {tip.reported_line for tip in tips}
        members = staff.authority_snapshot()
        reports: dict[duty_alert.Recipient, list[EndedRun]] = {}
        failures: list[str] = []
        for tip in tips:
            if tip.reported_line in known:
                continue
            try:
                if run := ended_run(repository, origin, tip, main_tip, members):
                    unit = staff.StaffId(tip.staff_id)
                    member = unit if members.by_id(unit) is not None else retired_units.parent_of_id(unit)
                    reports.setdefault(producer_map.kept_branch_recipient(member, members), []).append(run)
            except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused) as error:
                failures.append(f"{tip.branch}: {error}")
        for recipient, runs in reports.items():
            try:
                send_ended_runs(recipient, runs)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failures.append(str(error))
                continue
            known |= {run.tip.reported_line for run in runs}
            write_text_atomic(path, "".join(f"{line}\n" for line in sorted(known)))
        if failures:
            raise Refused("; ".join(failures))


# Use the installed readers on the other machine, including for worktrees without a staff row.
REMOTE_BRANCHES = """
import json, sys
from pathlib import Path
from scripts.lib import git_files
from scripts.worktree import tips, worktrees, worktree_records as records
from scripts.production import production_doc, staff

repo, key, units, documents = json.load(sys.stdin)
checkout = records.main_checkout_for_word(repo)
url = worktrees.single_push_url(worktrees.origin_push_urls(checkout))
if tips.origin_key(url) != key:
    raise ValueError("the peer checkout has a different origin")
holds = {}
for document in documents:
    row = staff.StaffRow.from_json(document)
    result = production_doc._registered_branch_protection(row)
    if isinstance(result, production_doc.UnresolvedOriginProtection):
        raise ValueError(result.reason)
    for name in result.names:
        holds.setdefault(name, f"{row.name} uses this production merge branch")
for owner, folder, unit in units:
    path = Path(folder)
    branch = records.git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if not branch:
        raise ValueError(f"{owner}: owner branch is unreadable")
    holds.setdefault(branch, f"{owner} has a present worktree on this branch")
    if unit and (saved := records.checkout_record(path)) and saved.branch:
        holds.setdefault(saved.branch, f"{owner} uses this unit branch")
for path, branch in records.worktree_branches(checkout).items():
    holds.setdefault(branch, f"worktree {path} uses this branch")
for branch, reason in worktrees.operation_branches(git_files.at(checkout).common_dir):
    holds.setdefault(branch, reason)
print(json.dumps(holds))
"""


def staff_machine(name: str) -> str:
    host = production_doc._protection_host(name)  # pyright: ignore[reportPrivateUsage]
    return host.alias if isinstance(host, remote.MachineAlias) else remote.local_machine()


def listing_row(row: staff.StaffRow) -> staff.StaffRow:
    """Use the local host name and the SSH alias for the peer."""
    if isinstance(row.worktree, staff.PresentWorktree) and development_roles.base_kind(row.kind) != "producer":
        row = replace(row, worktree=replace(row.worktree, machine=staff_machine(row.worktree.machine)))
    if (development_roles.base_kind(row.kind) == "showrunner"
            and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))):
        row = replace(row, doc=replace(row.doc, machine=staff_machine(row.doc.machine)))
    return row


def remote_holds(machine: str, repository: Path, origin: Origin, snapshot: staff.StaffSnapshot) -> dict[str, str]:
    resolver = session_staff.RowResolver(snapshot)
    local = remote.local_machine()
    units: list[tuple[str, str, bool]] = []
    for row in snapshot.rows:
        kind = development_roles.base_kind(row.kind)
        if kind == "producer" or not isinstance(row.worktree, staff.PresentWorktree):
            continue
        tree = resolver.unit_worktree(row)
        if isinstance(tree, staff.PresentWorktree) and tree.machine != local:
            if tree.machine != machine:
                raise Refused(f"machine {tree.machine} has no configured connection")
            units.append((row.name, str(tree.path), kind == "unit"))
    documents = [row.to_json() for row in production_doc.showrunners_with_production_documents(snapshot)
                 if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and row.doc.machine == machine]
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", machine, "~/.claude/scripts/lib/py -B -c " + shlex.quote(REMOTE_BRANCHES)],
        input=json.dumps([build_folders.repo_word(repository), origin.key, units, documents]),
        capture_output=True, text=True, check=False, timeout=30,
    )
    reply = cast(object, json.loads(good(result)))
    if not isinstance(reply, dict) or not all(isinstance(reason, str) and reason
                                             for reason in cast(dict[str, object], reply).values()):
        raise Refused("invalid worktree reply")
    return cast(dict[str, str], reply)


def list_protections(repository: Path, origin: Origin) -> dict[str, str]:
    """Use the first reason for each branch. An empty key keeps all remaining branches."""
    snapshot = staff.authority_snapshot()
    snapshot = replace(snapshot, rows=tuple(listing_row(row) for row in snapshot.rows))
    machine = remote.other_machine()
    reasons: dict[str, str] = {}
    for row in production_doc.showrunners_with_production_documents(snapshot):
        if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) or row.doc.machine == machine:
            continue
        result = production_doc._registered_branch_protection(row)  # pyright: ignore[reportPrivateUsage]
        if isinstance(result, production_doc.UnresolvedOriginProtection):
            reasons[""] = result.reason
            return reasons
        for name in result.names:
            _ = reasons.setdefault(name, f"{row.name} uses this production merge branch")
    for name, reason in worktrees.branch_holds(repository, snapshot, local_only=True):
        _ = reasons.setdefault(name, reason)
        if not name:
            return reasons
    try:
        for name, reason in remote_holds(machine, repository, origin, snapshot).items():
            _ = reasons.setdefault(name, reason)
    except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused) as error:
        reasons[""] = f"{machine}: cannot read worktrees: {error}"
    return reasons


CHECK_ERRORS = (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused, production_doc.Refusal,
                worktree_records.Refused, checkpoint_gate.Stop, KeyError, TypeError, OverflowError)


def list_landed(repository: Path, origin: Origin) -> None:
    heads: dict[str, str] = {}
    for line in good(git(repository, "ls-remote", "--heads", "--", origin.push_url)).split("\n"):
        commit, _, ref = line.partition("\t")
        branch = ref.removeprefix("refs/heads/")
        if (not COMMIT.fullmatch(commit) or not ref.startswith("refs/heads/") or not branch
                or any(ord(character) <= 32 for character in branch) or branch in heads):
            raise Refused("invalid origin branch list")
        heads[branch] = commit
    if "main" not in heads:
        raise Refused("origin has no main branch")
    main = heads["main"]
    if any(len(commit) != len(main) for commit in heads.values()):
        raise Refused("inconsistent origin commit lengths")
    _ = good(origin_deletion.fetch_without_refs(partial(git, repository), origin.push_url, main))
    if good(git(repository, "rev-parse", "--is-shallow-repository")) != "false":
        raise Refused("cannot read the full history of main in a shallow repository")
    wanted = set(heads.values())
    dates: dict[str, str] = {}
    for line in good(git(repository, "rev-list", "--timestamp", main)).split("\n"):
        stamp, _, commit = line.partition(" ")
        if not stamp.isdecimal() or not COMMIT.fullmatch(commit) or len(commit) != len(main):
            raise Refused("invalid main history")
        if commit in wanted:
            try:
                dates[commit] = datetime.fromtimestamp(int(stamp), UTC).date().isoformat()
            except OverflowError as error:
                raise Refused("invalid commit time") from error
    if main not in dates:
        raise Refused("main history lacks the origin tip")
    checks = TipChecks(repository, origin, listing=True)
    rows: list[tuple[str, str, str, str, str]] = []
    for branch, commit in heads.items():
        if branch == "main" or commit not in dates:
            continue
        answer, reason = checks.answer(branch, commit, None)
        rows.append((answer, branch, commit, dates[commit], " ".join(reason.split())))
    counts = [row[0] for row in rows]
    print(f"{origin.key}: {len(heads)} branches, {len(rows)} finished, {counts.count('can go')} can go, "
          + f"{counts.count('stays')} stay, {counts.count('release')} release")
    for row in sorted(rows):
        print(*row, sep="\t")


class Arguments(argparse.Namespace):
    list_only: bool = False
    verb: str = ""
    commit: str = ""
    item: str = ""
    run: str | None = None
    batch: str | None = None
    replaced: list[str] = []


def push(repository: Path, ledger: TipLedger, owner: staff.StaffRow, origin: Origin, args: Arguments) -> None:
    item = item_name(repository, args.item)
    commit = good(git(repository, "rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}"))
    kind = TipKind.RUN if args.run else TipKind.BATCH if args.batch else TipKind.HASH
    owner_id = str(owner.id)
    with ledger.locked() as rows:
        number = 1 + max((row.round for row in rows if row.staff_id == owner_id and row.item == item), default=0)
        name = branch_name(owner.name, item, number)
        ref = branch_ref(repository, name)
        records = [row for row in rows if row.branch == name and row.origin == origin.key]
        if any(row.state is not TipState.DELETED for row in records):
            raise Refused(f"{name}: the branch already has a tip record")
        now = datetime.now(UTC)
        tip = Tip(name, commit, owner.name, owner_id, item, number, kind, args.run or args.batch or None,
                  now.isoformat(), origin.key)
        with store.locked_append(ledger.path) as stream:
            create_tip(repository, tip, ref, origin, recover=not records)
            store.append_locked(stream, tip.ledger_row())
        for index, older in enumerate(rows):
            if (older.staff_id != owner_id or older.origin != origin.key or older.state is TipState.DELETED
                    or (older.item != item and older.kind is not TipKind.REPLACED
                        and older.state is not TipState.WAITING)):
                continue
            rows[index] = end_tip(repository, origin, older, now, queue_unit=owner.name, keeper=commit)
        ledger.save([*rows, tip], now)
    print(name)


def name_replaced(repository: Path, ledger: TipLedger, owner: staff.StaffRow, origin: Origin,
                  branches: Sequence[str]) -> None:
    owner_id = str(owner.id)
    run = partial(git, repository)
    with ledger.locked() as rows:
        now = datetime.now(UTC)
        for branch in dict.fromkeys(branches):
            ref = branch_ref(repository, branch)
            if any(row.branch == branch and row.origin == origin.key and row.staff_id != owner_id for row in rows):
                raise Refused(f"{branch}: another unit owns this branch by record")
            if reason := protection(repository, branch, ref):
                raise Refused(f"{branch}: {reason}")
            if not (commit := origin_deletion.exact_tip(run, ref, origin.push_url)):
                raise Refused(f"{branch}: origin has no such branch")
            for index, row in enumerate(rows):
                if row.branch == branch and row.origin == origin.key and row.state is not TipState.DELETED:
                    rows[index] = replace(row, commit=commit, kind=TipKind.REPLACED, use_id=None, state=TipState.PUSHED)
                    break
            else:
                rows.append(Tip(branch, commit, owner.name, owner_id, "", 0, TipKind.REPLACED, None,
                                now.isoformat(), origin.key))
        ledger.save(rows, now)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    verbs = parser.add_subparsers(dest="verb", required=True)
    pushing = verbs.add_parser("push")
    _ = pushing.add_argument("--item", default="")
    use = pushing.add_mutually_exclusive_group()
    _ = use.add_argument("--run")
    _ = use.add_argument("--batch")
    _ = pushing.add_argument("commit")
    naming = verbs.add_parser("name")
    _ = naming.add_argument("--replaced", nargs="+", required=True)
    landed = verbs.add_parser("landed", help="delete the round branches whose commit is on origin main")
    _ = landed.add_argument("--list", dest="list_only", action="store_true", help="list all finished origin branches")
    args = parser.parse_args(argv, namespace=Arguments())
    try:
        repository = git_files.locate(Path.cwd()).toplevel
        origin = read_origin(repository)
        if args.list_only:
            list_landed(repository, origin)
            return 0
        ledger = TipLedger.for_origin(origin)
        if args.verb == "landed":
            main_tip = origin_main(repository, origin)
            end_landed(repository, ledger, origin, main_tip)
            report_ended_runs(repository, ledger, origin, main_tip)
            return 0
        owner = caller_unit()
        if args.verb == "push":
            push(repository, ledger, owner, origin, args)
        else:
            name_replaced(repository, ledger, owner, origin, args.replaced)
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused, production_doc.Refusal,
            worktree_records.Refused) as error:
        print(f"tips: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
