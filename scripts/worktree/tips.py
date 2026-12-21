"""Record pushed tips and end the rounds they replace."""
from __future__ import annotations

import argparse
import json
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import sys
from typing import cast
from urllib.parse import unquote

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

from scripts.build_queue import admission_client, admission_protocol, admission_records
from scripts.buildlog import store
from scripts.lib import build_folders, conf, file_lock, git_files, origin_deletion, step_report
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.production import checkpoint_gate, land_queue, land_runs, merge_checkpoint, production_doc, staff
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


def batch_use(repository: Path, commit: str) -> str:
    """Check saved batches in the same Git common directory."""
    try:
        use = merge_checkpoint.saved_batch_use(git_files.at(repository), commit)
    except merge_checkpoint.UnreadableBatchRecord as error:
        return str(error)
    if isinstance(use, merge_checkpoint.SavedBatchUsesTip):
        return f"a batch resume record may use this tip ({use.path})"
    return ""


def copy_use(repository: Path, tip: Tip) -> str:
    """Check the copy folders for the tip's repository."""
    names = {build_folders.repo_word(repository)}
    # A local origin can change to a symlink after a copy starts.
    if Path(tip.origin).is_absolute():
        names.add(build_folders.build_repository_name(Path(tip.origin).name.removesuffix(".git")))
    for lease in build_folders.held_folder_leases(repositories=names):
        if isinstance(lease, build_folders.UnknownFolderLease):
            return f"cannot read the copy lease at {lease.path}: {lease.reason}"
        if lease.commit == tip.commit:
            return f"numbered copy {lease.path} holds the commit"
    return ""


def live_use(repository: Path, tip: Tip, queue_unit: str | None) -> str:
    """Name a use that needs the tip; a None queue unit skips the queue check."""
    if reason := copy_use(repository, tip):
        return reason
    commit = tip.commit
    if land_runs.holds(land_runs.running_lands(), commit):
        return "a running checkpoint names the commit"
    places = land_queue.places()
    if not isinstance(places, land_queue.NoLine) and (place := land_queue.place_of(places, commit)):
        return f"queued checkpoint {place.label} names the commit"
    return batch_use(repository, commit) or (queue_use(queue_unit) if queue_unit is not None else "")


def end_tip(repository: Path, origin: Origin, tip: Tip, now: datetime, *, queue_unit: str | None) -> Tip:
    """End a recorded tip if its branch and uses still allow it."""
    try:
        ref = branch_ref(repository, tip.branch)
        observed = origin_deletion.exact_tip(partial(git, repository), ref, origin.push_url)
        if not observed:
            return replace(tip, state=TipState.DELETED, deleted_at=now)
        if observed != tip.commit:
            raise Refused("the origin tip changed")
        if reason := protection(repository, tip.branch, ref):
            raise Refused(reason)
        if reason := live_use(repository, tip, queue_unit):
            step_report.report("branch", "kept", f"{tip.branch}: {WAITS_FOR_USE}: {' '.join(reason.splitlines())}")
            return replace(tip, state=TipState.WAITING)
        result = origin_deletion.delete(repository, "origin", ref, tip.commit, expected_push_url=origin.push_url)
        if isinstance(result, origin_deletion.Kept):
            raise Refused(result.reason)
        if isinstance(result, origin_deletion.Deleted):
            step_report.report("branch", "deleted", f"origin/{tip.branch}")
        return replace(tip, state=TipState.DELETED, deleted_at=now)
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused, production_doc.Refusal,
            worktree_records.Refused, checkpoint_gate.Stop) as error:
        step_report.report("branch", "kept", f"{tip.branch}: {' '.join(str(error).splitlines())}")
        return tip


def on_main(repository: Path, commit: str, main_tip: str) -> bool:
    """Tell if origin main holds the commit; a missing object reads as not on main."""
    return not git(repository, "merge-base", "--is-ancestor", commit, main_tip).returncode


def end_landed(repository: Path, ledger: TipLedger, origin: Origin) -> None:
    """End each recorded tip whose commit is on origin main.

    Main holds the commit, so a queue run can still read it: the queue check stays out.
    The deletions run outside the ledger lock, so a unit push does not wait for them.
    """
    main_tip = origin_deletion.exact_tip(partial(git, repository), "refs/heads/main", origin.push_url)
    if not main_tip:
        raise Refused("origin has no main branch")
    with ledger.locked() as rows:
        landed = [tip for tip in rows if tip.state is not TipState.DELETED and on_main(repository, tip.commit, main_tip)]
    now = datetime.now(UTC)
    ended = {tip: end_tip(repository, origin, tip, now, queue_unit=None) for tip in landed}
    with ledger.locked() as rows:
        # A row that changed since the first read keeps its newer state.
        ledger.save([ended.get(row, row) for row in rows], now)


class Arguments(argparse.Namespace):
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
            rows[index] = end_tip(repository, origin, older, now, queue_unit=owner.name)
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
    _ = verbs.add_parser("landed", help="delete the round branches whose commit is on origin main")
    args = parser.parse_args(argv, namespace=Arguments())
    try:
        repository = git_files.locate(Path.cwd()).toplevel
        origin = read_origin(repository)
        ledger = TipLedger.for_origin(origin)
        if args.verb == "landed":
            end_landed(repository, ledger, origin)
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
