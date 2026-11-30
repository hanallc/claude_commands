"""Remove one finished worktree and its assigned build output."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time
from typing import BinaryIO, cast

from scripts.agents import remote
from scripts.disks import cleanup_old_folders as cleanup
from scripts.lib import build_folder_lock, build_folders, conf, git_files, main_sync, removal_guard, scratch, session_move
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, create_text_atomic, sync_folder, write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.message import send_budget, session_records, session_send
from scripts.production import production_doc, staff, staff_sources, unit_config
from scripts.worktree import worktrees
from scripts.worktree.worktree_records import (
    PolicyUnavailable as PolicyUnavailable, PurgeMode as PurgeMode, purge_policy as purge_policy,
    WorktreeGenerationRecord, checkout_record_with_generation, read_record_with_generation, record_with_generation,
)
from scripts.worktree.worktree_records import MakeStage, RecordedWorktreeOutput, WorktreeRecord, state_folder


@dataclass(frozen=True)
class PublishedCheckpoint:
    """The published commit and its destination branch on origin."""

    destination: str
    tip: str
    unit: str = ""
    source: str = ""


@dataclass(frozen=True)
class UnitRetirement:
    """A request to prove that the unit members stopped for retirement."""

    unit: str
    session: str = ""


@dataclass(frozen=True, kw_only=True)
class _CommitStatus:
    outside_main: int | None = field(default=None, compare=False)
    on_destination: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class PurgedWorktree(_CommitStatus):
    checkout: Path
    output: Path
    registration: Path
    hold: Path | None = field(default=None, compare=False)


@dataclass(frozen=True)
class WorktreeWouldPurge(PurgedWorktree):
    """The checks permit removal in report mode."""


def removed_checkout(result: PurgeResult | None, checkout: Path) -> bool:
    return (isinstance(result, PurgedWorktree) and not isinstance(result, WorktreeWouldPurge)
            and result.checkout == checkout)


@dataclass(frozen=True)
class WorktreeInUse(_CommitStatus):
    kept: tuple[Path, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class WorktreeIdleUnknown(WorktreeInUse):
    """A report cannot prove that the checkout and output are idle."""


@dataclass(frozen=True)
class WorktreeNeedsReview(_CommitStatus):
    kept: tuple[Path, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class WorktreePurgePending(_CommitStatus):
    kept: tuple[Path, ...]
    reasons: tuple[str, ...]
    removed: tuple[Path, ...] = ()


type PurgeResult = PurgedWorktree | WorktreeInUse | WorktreeNeedsReview | WorktreePurgePending
type EndReason = PublishedCheckpoint | UnitRetirement


class _InUse(Exception):
    """A live owner or lock prevents removal."""


class _Unsafe(ValueError):
    """A required fact does not permit removal."""


class _Damaged(_Unsafe):
    """The saved transaction cannot authorize an action."""


@dataclass
class _Findings:
    review: list[str] = field(default_factory=list[str])
    busy: list[str] = field(default_factory=list[str])

    def result(self, paths: tuple[Path, ...]) -> WorktreeNeedsReview | WorktreeInUse | None:
        if self.review:
            return WorktreeNeedsReview(paths, tuple(dict.fromkeys(self.review + self.busy)))
        if self.busy:
            return WorktreeInUse(paths, tuple(dict.fromkeys(self.busy)))
        return None


@dataclass(frozen=True)
class _TreeProof:
    parent: removal_guard.Identity
    identity: removal_guard.Identity
    fingerprint: str


@dataclass(frozen=True)
class _Hold:
    wrapper: removal_guard.Identity
    original_ctime: int
    moved_ctime: int = 0
    removed: bool = False


@dataclass(frozen=True)
class _Pending:
    record: str
    common: removal_guard.Identity
    registration: Path
    checkout: _TreeProof | None
    output: _TreeProof | None
    entry: _TreeProof
    sidecars: dict[Path, build_folders.SidecarIdentity]
    ticket: str
    original: Path
    branch: str
    assigned_output: Path
    hold: _Hold | None = None
    registration_removed: bool = False
    done: bool = False
    removals: tuple[tuple[Path, Path | None], ...] = ()

    def held_folder(self) -> Path:
        return self.original.with_name(f".removal-{self.ticket}") / self.original.name


def _record_key(record: WorktreeRecord) -> str:
    return (record.generation if isinstance(record, WorktreeGenerationRecord)
            else hashlib.sha256(repr(record).encode()).hexdigest())


def _purge_folder() -> Path:
    return state_folder().parent / "purges"


_JOURNAL_LOCKED: ContextVar[bool] = ContextVar("purge_journal_locked", default=False)


@contextmanager
def _journal_transaction() -> Generator[None]:
    """Hold the move lock through validation and all dependent journal actions."""
    with worktrees.move_lock():
        token = _JOURNAL_LOCKED.set(True)
        try:
            yield
        finally:
            _JOURNAL_LOCKED.reset(token)


def _require_journal_lock() -> None:
    if not _JOURNAL_LOCKED.get():
        raise RuntimeError("the purge transaction requires the move lock")


def _sync_state_folders(folder: Path) -> None:
    # The home directory is the durable root for local state.
    home = Path.home().resolve()
    root = home if folder.is_relative_to(home) else Path(folder.anchor)
    current = folder
    while True:
        sync_folder(current)
        if current == root:
            return
        current = current.parent


def _durability_unknown(path: Path, error: OSError) -> AtomicDurabilityUnconfirmed:
    return AtomicDurabilityUnconfirmed(error.errno, f"durability unknown: {error}", str(path))


def _read_journal[T](path: Path, decode: Callable[[BinaryIO], T], *, observe: bool = False) -> T | None:
    if not observe:
        _require_journal_lock()
    _canonical(path)
    try:
        descriptor = os.open(path, (os.O_RDONLY if observe else os.O_RDWR) | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _Damaged(f"{path}: invalid journal file")
        try:
            state = decode(stream)
        except (ValueError, RecursionError) as error:
            raise _Damaged(f"{path}: damaged transaction. {error}") from error
        if not observe:
            try:
                os.fsync(descriptor)
                _sync_state_folders(path.parent)
            except OSError as error:
                raise _durability_unknown(path, error) from error
        if cleanup.entry_stamp(before) != cleanup.entry_stamp(path.lstat()):
            raise _Damaged(f"{path}: the journal changed during validation")
        return state


def _write_journal(path: Path, event: object, *, create: bool = False) -> None:
    _require_journal_lock()
    _canonical(path)
    line = json.dumps(event) + "\n"
    try:
        if create:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not create_text_atomic(path, line):
                raise _Unsafe(f"{path}: a checkout generation already exists")
            _sync_state_folders(path.parent)
        else:
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "a") as stream:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _Damaged(f"{path}: invalid journal file")
                _ = stream.write(line)
                stream.flush()
                os.fsync(descriptor)
    except OSError as error:
        raise _durability_unknown(path, error) from error


def _pending_file(key: str, *, observe: bool = False) -> Path | None:
    if not observe:
        _require_journal_lock()
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise _Damaged("invalid checkout generation key")
    matches = list(_purge_folder().glob(f"{key}-*.json"))
    if len(matches) > 1:
        raise _Unsafe(f"{key}: more than one purge transaction matches the worktree record")
    return next(iter(matches), None)


def _saved_identity(path: Path, value: object) -> removal_guard.Identity:
    match value:
        case [int(device), int(inode)] if type(device) is int and type(inode) is int and min(device, inode) >= 0:
            return device, inode
        case _:
            raise _Unsafe(f"{path}: invalid saved directory identity")


@dataclass(frozen=True)
class CheckoutGeneration:
    record: str
    original: Path
    branch: str
    repo: Path
    ticket: str
    identity: removal_guard.Identity | None

    def held_folder(self) -> Path:
        return self.original.with_name(f".removal-{self.ticket}") / self.original.name


@dataclass(frozen=True)
class RetirementEvidence:
    unit: str
    session: str
    config: str = ""
    date: str = ""
    pane_session: str = ""
    pane_id: str = ""
    pane_terminal: str = ""
    removed: bool = False
    retains_branch: bool = False


@dataclass(frozen=True)
class _Transaction:
    generation: CheckoutGeneration
    purge: _Pending | None = None
    retirement: RetirementEvidence | None = None
    successor: str = ""


def _saved_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path == Path("/") or ".." in path.parts or str(path) != value or "\0" in value:
        raise _Damaged(f"{value!r}: invalid saved path")
    return path


def _saved_output(owner: CheckoutGeneration, fields: dict[str, object]) -> Path:
    if "assigned_output" in fields:
        value = fields["assigned_output"]
        if not isinstance(value, str):
            raise _Damaged("the saved assignment is invalid")
        output = _saved_path(value)
    else:
        output = _earlier_output(owner, fields)
    form = build_folders.parse_form(output)
    if (not isinstance(form, build_folders.WorktreeOutput)
            or form.repo != build_folders.repo_word(owner.repo)
            or output != build_folders.output_path(form.repo, form.unit, form.short_name)
            or worktrees.paths_overlap(owner.original, output) or worktrees.paths_overlap(owner.repo, output)):
        raise _Damaged("the output is outside the saved assignment")
    return output


def _earlier_output(owner: CheckoutGeneration, fields: dict[str, object]) -> Path:
    record = checkout_record_with_generation(owner.original)
    if record is None:
        with suppress(FileNotFoundError):
            record = _read_end(_end_folder() / f"{owner.record}.json").record
    if record is not None:
        if (_record_key(record) != owner.record or Path(record.path) != owner.original
                or Path(record.repo) != owner.repo or record.branch != owner.branch
                or not isinstance(record.layout, RecordedWorktreeOutput)):
            raise _Damaged("the earlier purge plan has a different output assignment")
        return worktrees.checked_output(record.layout)
    names = fields.get("sidecars")
    if isinstance(names, dict):
        root = build_folders.build_root()
        claims = root / _CLAIM_FOLDER
        outputs: list[Path] = []
        for name in cast(dict[str, object], names):
            sidecar = _saved_path(name)
            if sidecar.is_relative_to(claims) and sidecar.name.endswith(".lock"):
                relative = sidecar.relative_to(claims)
                outputs.append(root / relative.with_name(relative.name.removesuffix(".lock")))
        if len(outputs) == 1:
            return outputs[0]
    raise _Damaged("the earlier purge plan has no saved output assignment")


def _decode_plan(path: Path, owner: CheckoutGeneration, value: object) -> _Pending:
    def tree(raw: object) -> _TreeProof | None:
        if raw is None:
            return None
        if isinstance(raw, dict):
            fields = cast(dict[str, object], raw)
            fingerprint = fields.get("fingerprint")
            if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return _TreeProof(_saved_identity(path, fields.get("parent")), _saved_identity(path, fields.get("identity")), fingerprint)
        raise _Damaged(f"{path}: invalid saved tree proof")

    if not isinstance(value, dict):
        raise _Damaged(f"{path}: invalid purge plan")
    fields = cast(dict[str, object], value)
    match fields:
        case {"common": common, "registration": str(registration), "checkout": checkout,
              "output": output, "entry": entry, "sidecars": sidecars} if isinstance(sidecars, dict):
            assigned = _saved_output(owner, fields)
            registered = _saved_path(registration)
            proof = tree(entry)
            checkout_proof = tree(checkout)
            if (registered.parent != owner.repo / ".git/worktrees" or proof is None
                    or checkout_proof is not None and owner.identity is not None
                    and checkout_proof.identity != owner.identity):
                raise _Damaged(f"{path}: the saved tree identities do not match the generation")
            allowed = {*_sidecar_names(owner.original), *_sidecar_names(assigned),
                       _claim_file(assigned, build_folders.build_root())}
            sides: dict[Path, build_folders.SidecarIdentity] = {}
            for name, stamp in cast(dict[str, object], sidecars).items():
                sidecar = _saved_path(name)
                match stamp:
                    case [int(device), int(inode), int(ctime)] if (
                            sidecar in allowed and type(device) is int and type(inode) is int and type(ctime) is int
                            and min(device, inode) >= 0 and ctime > 0):
                        sides[sidecar] = device, inode, ctime
                    case _:
                        raise _Damaged(f"{path}: invalid saved sidecar identity")
            return _Pending(owner.record, _saved_identity(path, common), registered, checkout_proof,
                            tree(output), proof, sides, owner.ticket, owner.original, owner.branch, assigned)
        case _:
            raise _Damaged(f"{path}: invalid purge plan")


def _generation_header(path: Path, value: object) -> _Transaction:
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        match fields:
            case {"version": 3 | 4, "record": str(key), "ticket": str(ticket), "original": str(original), "branch": str(branch)}:
                if (re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{32}", path.stem)
                        and path.stem == f"{key}-{ticket}" and branch and "\0" not in branch):
                    checkout = _saved_path(original)
                    if fields["version"] == 3:
                        registration = fields.get("registration")
                        if not isinstance(registration, str) or len(Path(registration).parents) < 3:
                            raise _Damaged("invalid saved registration path")
                        owner = CheckoutGeneration(key, checkout, branch, Path(registration).parents[2], ticket, None)
                        return _Transaction(owner, _decode_plan(path, owner, fields))
                    repo, identity = fields.get("repo"), fields.get("identity")
                    if isinstance(repo, str):
                        return _Transaction(CheckoutGeneration(
                            key, checkout, branch, _saved_path(repo), ticket,
                            _saved_identity(path, identity) if identity is not None else None))
            case _:
                pass
    raise _Damaged(f"{path}: invalid checkout generation")


def _decode_transaction(path: Path, stream: BinaryIO, *, header_only: bool = False) -> _Transaction:
    header = stream.readline()
    if not header.endswith(b"\n"):
        raise _Damaged("incomplete checkout generation")
    state = _generation_header(path, cast(object, json.loads(header)))
    if header_only:
        return state
    removals: list[tuple[Path, Path | None]] = []
    captured: dict[Path, Path] = {}
    completed: set[Path] = set()
    capture_names: set[Path] = set()
    for line in stream:
        if not line.endswith(b"\n"):
            raise _Damaged("incomplete transaction event")
        event = cast(object, json.loads(line))
        pending = state.purge
        evidence = state.retirement
        if isinstance(event, list):
            items = cast(list[object], event)
            if len(items) == 2 and items[0] == "plan":
                if pending is not None or state.successor:
                    raise _Damaged("the purge plan is out of order")
                state = replace(state, purge=_decode_plan(path, state.generation, items[1]))
                continue
        event = cast(object, event)
        match event:
            case ["retire", str(unit), str(session), str(config), str(date), str(pane_session),
                  str(pane_id), str(pane_terminal)] if evidence is None and unit and session and not state.successor:
                state = replace(state, retirement=RetirementEvidence(
                    unit, session, config, date, pane_session, pane_id, pane_terminal))
            case ["retired", True] if (evidence is not None and not evidence.removed and pending is not None
                                      and pending.done and not state.successor):
                state = replace(state, retirement=replace(evidence, removed=True, retains_branch=True))
            case ["successor", str(key)] if (not state.successor and evidence is not None and evidence.removed
                                            and key != state.generation.record and re.fullmatch(r"[0-9a-f]{64}", key)):
                state = replace(state, successor=key)
            case [str(original), (str() | None) as capture] if pending is not None and not pending.done:
                entry = _saved_path(original)
                roots = (pending.original, pending.assigned_output, pending.registration)
                allowed = (entry in pending.sidecars if pending.registration_removed else
                           any(entry.is_relative_to(root) for root in roots))
                if not allowed or entry in completed:
                    raise _Damaged(f"{entry}: removal is outside the saved trees or out of order")
                if capture is None and entry in captured and entry not in pending.sidecars:
                    completed.add(entry)
                    removals.append((entry, None))
                elif isinstance(capture, str):
                    saved = _saved_path(capture)
                    if (saved.parent.parent != entry.parent or saved.name != entry.name or saved in capture_names
                            or not re.fullmatch(r"\.removal-[a-f0-9]{32}", saved.parent.name)):
                        raise _Damaged(f"{saved}: invalid capture path")
                    captured[entry] = saved
                    capture_names.add(saved)
                    removals.append((entry, saved))
                else:
                    raise _Damaged(f"{entry}: removal has no capture record")
            case _ if pending is not None:
                state = replace(state, purge=_purge_event(pending, event))
            case _:
                raise _Damaged("invalid transaction event")
    if state.purge is not None:
        state = replace(state, purge=replace(state.purge, removals=tuple(removals)))
    return state


def _read_transaction(path: Path, *, observe: bool = False) -> _Transaction | None:
    state = _read_journal(path, lambda stream: _decode_transaction(path, stream), observe=observe)
    if state is None:
        return None
    previous = state
    visited = {state.generation.record}
    while previous.successor:
        if previous.successor in visited:
            raise _Damaged("the successor chain has a cycle")
        visited.add(previous.successor)
        successor = _pending_file(previous.successor, observe=observe)
        if successor is None:
            raise _Damaged("the successor generation is missing")
        target = _read_journal(successor, lambda stream, path=successor: _decode_transaction(path, stream),
                               observe=observe)
        owner = previous.generation
        if (target is None or (target.generation.original, target.generation.repo, target.generation.branch)
                != (owner.original, owner.repo, owner.branch) or target.generation.identity is None
                or target.generation.identity == owner.identity):
            raise _Damaged("the successor does not match the retired checkout")
        previous = target
    return state


def _purge_event(pending: _Pending, event: object) -> _Pending:
    hold = pending.hold
    match event:
        case ["hold", int(device), int(inode), int(ctime)] if (
                hold is None and not pending.registration_removed and pending.checkout is not None
                and type(device) is int and type(inode) is int and type(ctime) is int
                and min(device, inode) >= 0 and ctime > 0):
            return replace(pending, hold=_Hold((device, inode), ctime))
        case ["moved", int(ctime)] if (hold is not None and not hold.moved_ctime
                                      and type(ctime) is int and ctime >= hold.original_ctime):
            return replace(pending, hold=replace(hold, moved_ctime=ctime))
        case "registration removed" if not pending.registration_removed and (hold is None or hold.moved_ctime):
            return replace(pending, registration_removed=True)
        case "done" if pending.registration_removed and not pending.done:
            return replace(pending, done=True)
        case "hold removed" if pending.registration_removed and hold is not None and hold.moved_ctime and not hold.removed:
            return replace(pending, hold=replace(hold, removed=True))
        case _:
            raise _Damaged("invalid purge event")


def _read_pending(path: Path) -> _Pending | None:
    state = _read_transaction(path)
    if state is None:
        raise _Damaged(f"{path}: the purge transaction disappeared")
    return state.purge


def _write_generation(path: Path, generation: CheckoutGeneration) -> None:
    fields = {**asdict(generation), "version": 4, "original": str(generation.original), "repo": str(generation.repo)}
    _write_journal(path, fields, create=True)


def _write_pending(path: Path, pending: _Pending) -> None:
    state = _read_transaction(path)
    if state is None:
        generation = CheckoutGeneration(pending.record, pending.original, pending.branch,
                                        pending.registration.parents[2], pending.ticket,
                                        pending.checkout.identity if pending.checkout is not None else None)
        _write_generation(path, generation)
    elif state.purge is not None or state.successor:
        raise _Unsafe(f"{path}: a purge plan already exists or the generation is superseded")
    fields = {"common": pending.common, "registration": str(pending.registration), "entry": asdict(pending.entry),
              "checkout": asdict(pending.checkout) if pending.checkout is not None else None,
              "assigned_output": str(pending.assigned_output),
              "output": asdict(pending.output) if pending.output is not None else None,
              "sidecars": {str(name): value for name, value in pending.sidecars.items()}}
    _write_journal(path, ["plan", fields])


def _canonical(path: Path) -> None:
    if not path.is_absolute() or path == Path("/") or ".." in path.parts or path.resolve() != path:
        raise _Unsafe(f"{path}: expected an absolute path without links or aliases")


def _mounts_for(checkout: Path, output: Path, entry: Path, bounds: cleanup.CleanupBounds,
                points: tuple[Path, ...]) -> None:
    _clear_mounts((checkout, output, entry), points)
    for path, base in ((checkout, bounds.home), (entry, bounds.home), (output, bounds.build)):
        if any(path.is_relative_to(point) and point != base and point.is_relative_to(base) for point in points):
            raise _Unsafe(f"{path}: a mount is between the managed root and the path")


def _present(path: Path) -> bool:
    try:
        _ = path.lstat()
        return True
    except FileNotFoundError:
        return False


def _git(path: Path, *args: str, fetch: bool = False, accepted: tuple[int, ...] = (0,),
         input_text: str | None = None) -> str:
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_") or name in {
               "GIT_ALLOW_PROTOCOL", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
               "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT",
           }}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_GRAFT_FILE=os.devnull)
    result = subprocess.run(
        ("git", "--no-optional-locks", "--no-replace-objects", "-C", str(path),
         *cleanup.git_read_options(), "-c", "core.ignoreStat=false", "-c", "core.trustctime=true",
         "-c", "core.checkStat=default", "-c", "core.filemode=true", *args),
        env=env, stdin=subprocess.DEVNULL if input_text is None else None, input=input_text,
        capture_output=True, text=True, errors="surrogateescape",
        timeout=main_sync.FETCH_TIMEOUT_SECONDS if fetch else build_folders.repository_git_timeout(), check=False)
    if result.returncode not in accepted:
        raise _Unsafe(failure_detail(result))
    return result.stdout


def _oid(value: str) -> bool:
    return re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None


def _origin_tips(repo: Path, reason: EndReason, *, mode: PurgeMode) -> dict[str, str]:
    names = {"refs/heads/main"}
    if isinstance(reason, PublishedCheckpoint):
        _ = _git(repo, "check-ref-format", f"refs/heads/{reason.destination}")
        names.add(f"refs/heads/{reason.destination}")
    tips: dict[str, str] = {}
    for line in _git(repo, "ls-remote", "--refs", "--", "origin", *sorted(names), fetch=True).splitlines():
        oid, _, ref = line.partition("\t")
        if ref not in names or ref in tips or not _oid(oid):
            raise _Unsafe("origin returned an invalid branch tip")
        tips[ref] = oid
    main = tips.get("refs/heads/main")
    if main is None:
        raise _Unsafe("origin did not advertise main")
    if mode is PurgeMode.REMOVE:
        _fetch_tips(repo, main)
    return tips


def _fetch_tips(repo: Path, tip: str) -> None:
    # Fetch the advertised objects without changing a branch, a tag, or FETCH_HEAD.
    _ = _git(repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune", "--no-prune-tags",
             "--no-recurse-submodules", "--no-auto-maintenance", "--no-write-commit-graph", "--refmap=",
             "--", "origin", tip, fetch=True)


def _registration(path: Path, repo: git_files.Checkout, branch: str, bounds: cleanup.CleanupBounds,
                  pending: _Pending | None) -> git_files.Checkout | None:
    common = repo.common_dir
    registrations = _git(repo.toplevel, "worktree", "list", "--porcelain", "-z")
    matches: list[set[str]] = []
    for section in registrations.split("\0\0"):
        fields = set(section.split("\0"))
        if f"worktree {path}" in fields:
            matches.append(fields)
        elif f"branch refs/heads/{branch}" in fields:
            raise _Unsafe("the Git registration does not match")
    if _present(path):
        found = cleanup.checked_git_files(path, bounds)
    elif pending is not None:
        if not _present(pending.registration):
            if matches:
                raise _Unsafe("Git still lists the missing registration")
            return None
        found = _read_registration(path, common, pending.registration, bounds)
    else:
        root = common / "worktrees"
        _canonical(root)
        entries = [entry for entry in root.iterdir()
                   if _backlink(entry) == path / ".git"]
        if len(entries) != 1:
            raise _Unsafe("cannot identify the missing checkout's exact Git registration")
        found = _read_registration(path, common, entries[0], bounds)
    if (not cleanup.is_worktree_registration(found) or found.common_dir != common or len(matches) != 1):
        raise _Unsafe("the Git registration does not match")
    if git_files.head(found) != git_files.OnBranch(branch) or f"branch refs/heads/{branch}" not in matches[0]:
        raise _Unsafe(f"HEAD is detached or does not name the recorded branch {branch}")
    return found


def _backlink(entry: Path) -> Path:
    _canonical(entry)
    return Path(os.path.normpath(entry / cleanup.read_git_pointer(entry / "gitdir")))


def _read_registration(path: Path, common: Path, entry: Path,
                       bounds: cleanup.CleanupBounds) -> git_files.Checkout:
    if entry.parent != common / "worktrees" or _backlink(entry) != path / ".git":
        raise _Unsafe("the Git registration does not point to the recorded checkout")
    cleanup.check_git_pointer(entry / "commondir", common, bounds, exclude_gate=True)
    return git_files.Checkout(path, entry, common, entry.lstat(), common.lstat())


def _unit_owner(record: WorktreeRecord, membership: staff.StaffSnapshot,
                proven_owner: str = "") -> staff.StaffRow | None:
    if not record.owner:
        owner = membership.by_id(staff.StaffId(proven_owner)) if proven_owner else None
        return owner if owner is not None and owner.kind == "unit" else None
    owner = membership.owner_of(record.owner)
    if owner is not None:
        return owner if owner.kind == "unit" else None
    legacy = [row for row in membership.find(kind="unit") if row.name == record.owner]
    return legacy[0] if len(legacy) == 1 else None


def _prove_stopped(membership: staff.StaffSnapshot, unit: staff.StaffRow) -> frozenset[staff.StaffId]:
    members = (unit, *membership.find(parent=unit.id))
    for member in members:
        state = session_records.session_liveness(member.current_session)
        if not isinstance(state, session_records.SessionNotLive):
            raise _InUse(f"cannot prove that {member.name} stopped")
        staff_sources.require_worker_stopped(membership, member.id)
    return frozenset(member.id for member in members)


def _staff_findings(record: WorktreeRecord, layout: RecordedWorktreeOutput, reason: EndReason,
                    paths: tuple[Path, ...], findings: _Findings) -> staff.StaffRow | None:
    try:
        membership = staff.authority_snapshot()
    except (OSError, ValueError, staff.StaffRefused) as error:
        findings.busy.append(f"cannot check staff ownership: {error}")
        return None
    owner = _unit_owner(record, membership, reason.unit if isinstance(reason, PublishedCheckpoint) else "")
    if (owner is None or owner.name != layout.unit or
            reason.unit and reason.unit not in (owner.id, owner.name)):
        findings.review.append("the end event does not match the recorded owning unit")
    if isinstance(reason, UnitRetirement) and reason.session and (
            owner is None or owner.current_session != reason.session):
        findings.busy.append("the unit session changed after retirement")
    machine = remote.local_machine()
    if (owner is not None and isinstance(owner.worktree, staff.PresentWorktree)
            and owner.worktree.machine.casefold() != machine.casefold()):
        findings.busy.append(f"staff row {owner.name} has a worktree on {owner.worktree.machine}")
    holders = [row for row in membership.all_rows if isinstance(location := row.worktree, staff.PresentWorktree)
               and location.machine.casefold() == machine.casefold()
               and any(worktrees.paths_overlap(location.path.resolve(), path) for path in paths)]
    stopped: frozenset[staff.StaffId] = frozenset()
    if isinstance(reason, UnitRetirement) and owner is not None:
        try:
            stopped = _prove_stopped(membership, owner)
        except (_InUse, OSError, ValueError, staff.StaffRefused) as error:
            findings.busy.append(str(error))
    for row in holders:
        if row.id not in stopped and isinstance(location := row.worktree, staff.PresentWorktree):
            findings.busy.append(f"staff row {row.name} holds {location.path}")
    return owner


def _git_locks(checkout: git_files.Checkout, findings: _Findings) -> None:
    for lock in sorted(checkout.common_dir.glob("*.lock")):
        # These application locks stay on disk after publication.
        if (lock.name in ("main-push.lock", "production-live-paths.lock", "build-copy-config.lock")
                or lock.name.startswith("showrunner-merge-")):
            continue
        findings.busy.append(f"Git lock held: {lock}")
    for lock in sorted((checkout.common_dir / "refs").rglob("*.lock")):
        findings.busy.append(f"Git lock held: {lock}")


def _saved_unit_config(path: Path, reason: EndReason, owner: staff.StaffRow | None, mode: PurgeMode) -> bool:
    if (not isinstance(reason, UnitRetirement) or owner is None
            or not isinstance(owner.worktree, staff.PresentWorktree) or owner.worktree.path != path):
        return False
    try:
        return bool(_git(path, "check-ignore", "--", ".unit.toml", accepted=(0, 1)).strip()
                    and unit_config.has_saved_source(owner.id, path, permit_legacy=mode is PurgeMode.REPORT))
    except (OSError, ValueError):
        return False


def _git_changes(checkout: git_files.Checkout, repo: Path, branch: str, findings: _Findings, *,
                 reason: EndReason, owner: staff.StaffRow | None, mode: PurgeMode) -> None:
    path, entry = checkout.toplevel, checkout.git_dir
    if _git(repo, "for-each-ref", "--format=%(refname)", "refs/stash").strip():
        stash = _git(repo, "reflog", "show", "--format=%gs", "refs/stash").splitlines()
        if not stash or any(not line.startswith(("On ", "WIP on ")) for line in stash):
            findings.review.append("cannot verify the stash branches")
        if any(line.startswith((f"On {branch}:", f"WIP on {branch}:")) for line in stash):
            findings.review.append(f"stash for branch {branch}")
    if not _present(path):
        staged = _git(repo, f"--git-dir={entry}", "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
        findings.review.extend(f"staged: {name}" for name in staged.split("\0") if name)
        return
    changes = _git(path, f"--work-tree={path}", "-c", "status.renames=false", "status", "--porcelain=v1", "-z",
                   "--untracked-files=no", "--ignore-submodules=none")
    for change in changes.split("\0"):
        if not change:
            continue
        index, workdir, name = change[0], change[1], change[3:]
        if index != " ":
            findings.review.append(f"staged: {name}")
        if workdir != " ":
            findings.review.append(f"unstaged: {name}")
    # Without exclude rules Git lists ignored files as well.
    others = _git(path, "ls-files", "--others", "-z")
    for name in others.split("\0"):
        if name and name != "target" and (name != ".unit.toml" or not _saved_unit_config(path, reason, owner, mode)):
            findings.review.append(f"untracked: {name}")
    tracked = _git(path, "ls-files", "-v", "-z")
    findings.review.extend(f"unverified index entry: {item[2:]}" for item in tracked.split("\0")
                           if item and (item[0] == "S" or item[0].islower()))
    for item in _git(path, "ls-files", "--stage", "-z").split("\0"):
        if item.startswith("160000 "):
            name = item.partition("\t")[2]
            link = path / name
            if name and not link.is_symlink() and link.is_dir() and any(link.iterdir()):
                findings.review.append(f"submodule has unverified entries: {name}")


def _read_head_reflog(path: Path, before: os.stat_result) -> frozenset[str]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    commits: set[str] = set()
    with os.fdopen(descriptor, "rb") as source:
        if not os.path.samestat(before, os.fstat(source.fileno())):
            raise _Unsafe(f"{path}: the HEAD reflog changed")
        for line in source:
            fields = line.split(b" ", 2)
            if len(fields) != 3 or not line.endswith(b"\n"):
                raise _Unsafe(f"{path}: invalid HEAD reflog entry")
            for value in fields[:2]:
                oid = value.decode("ascii")
                if not _oid(oid):
                    raise _Unsafe(f"{path}: invalid commit ID")
                if oid.strip("0"):
                    commits.add(oid)
    return frozenset(commits)


def _registration_commits(repo: Path, checkout: git_files.Checkout | None,
                          findings: _Findings) -> tuple[str, frozenset[str]]:
    if checkout is None:
        return "", frozenset()
    if _git(repo, "config", "--get", "extensions.refStorage", accepted=(0, 1)).strip() not in ("", "files"):
        raise _Unsafe("unsupported worktree ref storage")
    directory = checkout.git_dir
    orig_head = ""
    # Unrecognized files keep an otherwise landed pair.
    for path in sorted(directory.iterdir()):
        name = path.name
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and (name == "logs" or name == "refs" and not any(path.iterdir())):
            continue
        if stat.S_ISREG(mode) and name in ("HEAD", "commondir", "gitdir", "index", "COMMIT_EDITMSG", "FETCH_HEAD"):
            continue
        if stat.S_ISREG(mode) and name == "ORIG_HEAD":
            orig_head = cleanup.read_git_pointer(path)
            if not _oid(orig_head):
                raise _Unsafe(f"{path}: invalid commit ID")
            continue
        if name == "locked":
            findings.busy.append("git worktree locked")
        elif name.endswith(".lock"):
            findings.busy.append(f"Git lock held: {path}")
        elif name in ("rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                      "REVERT_HEAD", "sequencer", "BISECT_START"):
            findings.review.append(f"unfinished Git operation: {name}")
        else:
            findings.review.append(f"{path}: unexpected worktree registration entry")
    reflog: frozenset[str] = frozenset()
    with suppress(FileNotFoundError):
        logs = directory / "logs"
        if not stat.S_ISDIR(logs.lstat().st_mode):
            return orig_head, reflog
        for log in sorted(logs.iterdir()):
            before = log.lstat()
            if log.name != "HEAD" or not stat.S_ISREG(before.st_mode):
                findings.review.append(f"{log}: unexpected worktree reflog entry")
                continue
            reflog = _read_head_reflog(log, before)
    return orig_head, reflog


def _git_landing(repo: Path, branch: str, base: str, reason: EndReason, findings: _Findings,
                 status: list[_CommitStatus], worktree_commits: tuple[str, frozenset[str]], *, mode: PurgeMode) -> str:
    head = _git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}").strip()
    if not _oid(head) or _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise _Unsafe("cannot verify complete Git history")
    tips = _origin_tips(repo, reason, mode=mode)
    main = tips["refs/heads/main"]
    orig_head, reflog = worktree_commits
    if orig_head and _git(repo, "cat-file", "-t", orig_head).strip() != "commit":
        raise _Unsafe(f"ORIG_HEAD does not name a commit: {orig_head}")
    revisions = "\n".join(sorted(reflog | {orig_head} if orig_head else reflog))
    commits = _git(repo, "rev-list", head, f"^{main}", "--stdin", input_text=revisions).splitlines()
    status.append(_CommitStatus(outside_main=len(commits)))
    findings.review.extend(f"commit not on origin/main: {commit}" +
                           (" (ORIG_HEAD)" if commit == orig_head else "") for commit in commits)
    if isinstance(reason, PublishedCheckpoint):
        if not _oid(reason.tip) or not _oid(base):
            raise _Unsafe("the checkpoint or recorded base is not a commit ID")
        if not _git(repo, "rev-list", "-n", "1", head, "--not", base).strip():
            findings.review.append("the worktree has no commit of its own")
        if reason.source and (not _oid(reason.source)
                              or _git(repo, "rev-list", "-n", "1", reason.source, "--not", head).strip()):
            findings.review.append("the branch no longer contains the recorded source commit")
        if not commits:
            return head
        destination = tips.get(f"refs/heads/{reason.destination}")
        if destination is None:
            findings.review.append("origin did not advertise the destination branch")
            return head
        if destination != main and mode is PurgeMode.REMOVE:
            _fetch_tips(repo, destination)
        if _git(repo, "rev-list", "-n", "1", reason.tip, "--not", destination).strip():
            findings.review.append("the checkpoint commit is absent from its origin branch")
        elif reason.destination != "main" and not _git(
                repo, "rev-list", "-n", "1", head, f"^{main}", f"^{destination}", "--stdin",
                input_text=revisions).strip():
            status[-1] = replace(status[-1], on_destination=True)
        if reason.source:
            if not _oid(reason.source) or _git(repo, "rev-list", "-n", "1", reason.source,
                                               "--not", reason.tip).strip():
                findings.review.append("the checkpoint does not contain the recorded source commit")
            if reason.destination != "main" and _git(
                    repo, "rev-list", "-n", "1", head, "--not", main, destination).strip():
                findings.review.append("worktree commits are absent from the destination branch")
        elif reason.destination != "main" and _git(
                repo, "rev-list", "-n", "1", head, "--not", main, reason.tip).strip():
            findings.review.append("the published checkpoint does not contain the worktree on the destination branch")
    return head


def _clear_mounts(paths: tuple[Path, ...], points: tuple[Path, ...]) -> None:
    if Path("/") not in points or any(not mount.is_absolute() for mount in points):
        raise _Unsafe("cannot verify the mount table")
    for path in paths:
        if any(mount.is_relative_to(path) for mount in points):
            raise _Unsafe(f"{path}: a mount is at or below the path")


def _managed_mac_paths(home: Path, paths: tuple[Path, ...]) -> None:
    if sys.platform != "darwin":
        return
    for path in paths:
        if path == home or not path.is_relative_to(home):
            raise _Unsafe(f"{path}: outside the managed account")
        for parent in (path, *path.parents):
            if not parent.is_relative_to(home):
                break
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise _Unsafe(f"{parent}: another account can change the path")
    # The strict Mac process scan covers only the managed account.
    for parent in (home, *home.parents):
        info = parent.lstat()
        if info.st_uid == os.geteuid() and not info.st_mode & 0o011:
            listing = subprocess.run(("/bin/ls", "-lde", str(parent)), check=True, text=True, capture_output=True,
                                     timeout=build_folders.repository_git_timeout())
            mode = listing.stdout.partition(" ")[0]
            if mode.startswith("d") and not mode.endswith("+"):
                return
    raise _Unsafe("cannot verify that the managed account controls access")


def _snapshot(stack: ExitStack, guard: cleanup.CleanupGuard, path: Path, *,
              checkout: git_files.Checkout | None = None,
              registration: bool = False,
              verify_attributes: bool = False) -> tuple[removal_guard.CleanupTarget, cleanup.CleanupTree, _TreeProof]:
    checked = stack.enter_context(guard.check_registration(checkout)
                                  if registration and checkout is not None else guard.check(path))
    entries: dict[Path, cleanup.CleanupEntry] = {}
    tree = cleanup.inspect_purge_tree(checked, entries, verify_attributes=verify_attributes)
    expected = cleanup.CleanupGit.CHECKOUT if checkout is not None and not registration else cleanup.CleanupGit.NONE
    if tree.git is not expected:
        raise _Unsafe(f"{path}: unexpected Git metadata")
    if sys.platform == "darwin" and any(item.stamp.uid != os.geteuid() for item in entries.values()):
        raise _Unsafe(f"{path}: an entry belongs to another account")
    kind = removal_guard.CleanupRemoval.SAVED_CHECKOUT if expected is cleanup.CleanupGit.CHECKOUT else (
        removal_guard.CleanupRemoval.PLAIN)
    approval = removal_guard.ApprovedCleanup(entries, kind)
    proof = _TreeProof(checked.parent_identity, removal_guard.identity(checked.info), tree.fingerprint)
    return removal_guard.CleanupTarget(checked, approval), tree, proof


def _lease(stack: ExitStack, path: Path, fds: list[int], findings: _Findings) -> build_folders.FolderRemovalLease:
    # The move and claim locks reserve the names. Only an orphaned lease needs a temporary file lock.
    lease_file = build_folders.lease_path(path)
    lease = stack.enter_context(build_folders.folder_removal_lease(
        path, children=True, wait=False, root=Path("/"), transient_lock=_present(lease_file), probe_fds=fds))
    if isinstance(lease, build_folders.RemovalLockHeld):
        findings.busy.append(f"folder lock held: {lease.lock}")
    elif isinstance(lease, build_folders.RefusedRemovalLease):
        findings.busy.append(f"{path}: a folder lock is held or unreadable")
    return lease


_CLAIM_FOLDER = ".build-claim-locks"


def _claim_path(path: Path, root: Path) -> Path:
    return root / _CLAIM_FOLDER / path.relative_to(root)


def _claim_file(path: Path, root: Path) -> Path:
    lock = _claim_path(path, root)
    return lock.with_name(lock.name + ".lock")


def _claim_mounts(file: Path, root: Path, points: tuple[Path, ...]) -> None:
    _clear_mounts((file,), points)
    if any(file.is_relative_to(mount) and mount != root and mount.is_relative_to(root) for mount in points):
        raise _Unsafe(f"{file}: a mount is between the build root and the claim file")


def _check_claim(path: Path, root: Path, held: int, parent: int) -> None:
    file = _claim_file(path, root)
    lock = _claim_path(path, root)
    _canonical(file)
    _claim_mounts(file, root, removal_guard.platform_mount_points())
    root_fd = os.open(root, removal_guard.DIRECTORY_FLAGS)
    try:
        if len({removal_guard.mount_id(fd) for fd in (root_fd, parent, held)}) != 1:
            raise _Unsafe(f"{file}: the claim is on another mount")
    finally:
        os.close(root_fd)
    if (not build_folder_lock.parent_current(lock, parent)
            or not build_folder_lock.lock_current(lock, parent, held)):
        raise _Unsafe(f"{file}: the claim lock changed")


def _sidecar_stamp(info: os.stat_result) -> build_folders.SidecarIdentity:
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _remove_claim(path: Path, root: Path, held: int, expected: build_folders.SidecarIdentity, *,
                  staged: Callable[[Path, Path], None] | None = None) -> bool:
    with build_folder_lock.open_folder_parent(_claim_path(path, root), root, create=False) as parent:
        _check_claim(path, root, held, parent)
        before = os.fstat(held)
        if _sidecar_stamp(before) != expected or _present(path):
            return False
        removal_guard.remove_checked_entry(parent, _claim_file(path, root), before, staged=staged)
        os.fsync(parent)
        return True


def remove_orphan_claim_locks(root: Path) -> tuple[Path, ...]:
    """Remove only absent folders' claim files that can be locked."""
    _canonical(root)
    claims = root / _CLAIM_FOLDER
    _canonical(claims)
    _managed_mac_paths(Path.home().resolve(), (root, claims))
    _clear_mounts((claims,), removal_guard.platform_mount_points())
    with _journal_transaction():
        protected: set[Path] = set()
        for file in _purge_folder().glob("*.json"):
            try:
                pending = _read_pending(file)
            except (OSError, ValueError) as error:
                _end_report(file, "", None, f"Skipped orphan claim cleanup. {error}")
                return ()
            if pending is not None and not pending.done:
                protected.update(pending.sidecars)
        return _remove_free_orphan_claims(root, claims, protected)


def _remove_free_orphan_claims(root: Path, claims: Path, protected: set[Path]) -> tuple[Path, ...]:
    removed: list[Path] = []
    for folder, children, names in os.walk(claims, followlinks=False):
        children[:] = [child for child in children if not child.startswith(".removal-")]
        for name in sorted(names):
            if not name.endswith(".lock") or name.removesuffix(".lock") in ("", ".", "..", ".nested-claims"):
                continue
            file = Path(folder) / name
            if file in protected:
                continue
            path = root / file.relative_to(claims).with_name(name.removesuffix(".lock"))
            with suppress(OSError, ValueError):
                expected = _sidecar_stamp(file.lstat())
                if _present(path):
                    continue
                _canonical(path)
                with build_folders.build_folder_claim_lock(path, root, exclusive=True, create=False) as held:
                    if held is not None and _remove_claim(path, root, held, expected=expected):
                        removed.append(file)
    return tuple(removed)


def _sidecar_names(folder: Path) -> tuple[Path, Path]:
    return build_folders.lease_path(folder), folder.with_name(folder.name + ".lock")


def _transient_sidecars(leases: list[build_folders.FolderRemovalLease]) -> frozenset[Path]:
    return frozenset(_sidecar_names(lease.folder)[1] for lease in leases
                     if isinstance(lease, build_folders.HeldFolderRemovalLease) and lease.created)


def _sidecar_proofs(leases: list[build_folders.FolderRemovalLease], claim_file: Path,
                    claim: int | None) -> dict[Path, build_folders.SidecarIdentity]:
    proofs = {lease.folder.with_name(name): identity for lease in leases
              if isinstance(lease, build_folders.HeldFolderRemovalLease)
              for name, identity in lease.sidecar_identities().items() if not lease.created or not name.endswith(".lock")}
    if claim is not None:
        proofs[claim_file] = _sidecar_stamp(os.fstat(claim))
    return proofs


def _check_sidecars(names: tuple[Path, ...], observed: dict[Path, build_folders.SidecarIdentity],
                    approved: dict[Path, build_folders.SidecarIdentity]) -> None:
    for path in names:
        if not _present(path):
            continue
        if path not in observed or observed[path] != approved.get(path):
            raise _Unsafe(f"{path}: a lease or claim sidecar changed")


def _hold_wrapper(descriptor: int, parent_mount: str, folder: Path) -> os.stat_result:
    info = os.fstat(descriptor)
    if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
            or removal_guard.mount_id(descriptor) != parent_mount):
        raise _Unsafe(f"{folder}: the hold folder is not private or crosses a mount")
    return info


def _restore_capture(parent: int, wrapper: int, pending: _Pending) -> None:
    folder = pending.held_folder()
    assert pending.hold is not None and isinstance(pending.checkout, _TreeProof)
    try:
        if (removal_guard.identity(os.fstat(parent)) != pending.checkout.parent
                or not build_folder_lock.parent_current(folder.parent, parent)
                or removal_guard.mount_id(parent) != removal_guard.mount_id(wrapper)):
            raise _Unsafe("the original parent changed")
        removal_guard.require_identity(parent, folder.parent.name, pending.hold.wrapper)
        session_move.rename_exclusive(wrapper, folder.name, parent, pending.original.name)
    except (OSError, ValueError, removal_guard.Refused) as error:
        actual = folder if _present(folder) else pending.original
        raise _Unsafe(f"{actual}: cannot confirm restoration of the captured entry. {error}") from error
    raise _Unsafe(f"{pending.original}: restored the entry captured during the hold rename")


def _hold_checkout(target: removal_guard.CleanupTarget, journal: Path, pending: _Pending) -> _Pending:
    checked = target.checked
    previous = pending.checkout
    assert isinstance(previous, _TreeProof)
    folder = pending.held_folder()
    name = folder.parent.name
    if pending.hold is None:
        os.mkdir(name, mode=0o700, dir_fd=checked.parent)
    descriptor = os.open(name, removal_guard.DIRECTORY_FLAGS, dir_fd=checked.parent)
    try:
        wrapper = removal_guard.identity(_hold_wrapper(descriptor, checked.mount, folder.parent))
        if os.listdir(descriptor):
            raise _Unsafe(f"{folder.parent}: the hold folder is not empty")
        intent = _Hold(wrapper, checked.info.st_ctime_ns)
        if pending.hold is None:
            os.fsync(checked.parent)
            _write_journal(journal, ["hold", *wrapper, intent.original_ctime])
            pending = replace(pending, hold=intent)
        elif pending.hold != intent:
            raise _Unsafe(f"{folder.parent}: the hold intent changed")
        removal_guard.check_cleanup(checked, target.approval)
        removal_guard.require_identity(checked.parent, name, wrapper)
        session_move.rename_exclusive(checked.parent, checked.name, descriptor, checked.name)
        moved = os.stat(checked.name, dir_fd=descriptor, follow_symlinks=False)
        removal_guard.require_identity(checked.parent, name, wrapper)
        if removal_guard.identity(moved) != previous.identity:
            _restore_capture(checked.parent, descriptor, pending)
        if cleanup.entry_stamp(moved)[:-1] != cleanup.entry_stamp(checked.info)[:-1]:
            raise _Unsafe(f"{folder}: the checkout changed during the hold rename")
        _write_journal(journal, ["moved", moved.st_ctime_ns])
        return replace(pending, hold=replace(intent, moved_ctime=moved.st_ctime_ns))
    finally:
        os.close(descriptor)


def _check_hold(journal: Path, pending: _Pending) -> bool:
    hold, previous = pending.hold, pending.checkout
    assert hold is not None and isinstance(previous, _TreeProof)
    folder = pending.held_folder()
    _canonical(folder.parent)
    bounds = cleanup.CleanupBounds(Path.home().resolve(), build_folders.build_root(), frozenset())
    _managed_mac_paths(bounds.home, (folder,))
    _clear_mounts((folder.parent,), removal_guard.platform_mount_points())
    with build_folder_lock.folder_parent(folder.parent, Path("/"), create=False) as parent:
        if not _present(folder.parent) and hold.moved_ctime and pending.registration_removed:
            os.fsync(parent)
            _write_journal(journal, "hold removed")
            return True
        removal_guard.require_identity(parent, folder.parent.name, hold.wrapper)
        wrapper = os.open(folder.parent.name, removal_guard.DIRECTORY_FLAGS, dir_fd=parent)
        try:
            wrapper_info = _hold_wrapper(wrapper, removal_guard.mount_id(parent), folder.parent)
            if removal_guard.identity(wrapper_info) != hold.wrapper:
                raise _Unsafe("the hold folder changed identity")
            try:
                info = os.stat(folder.name, dir_fd=wrapper, follow_symlinks=False)
            except FileNotFoundError:
                if not hold.moved_ctime:
                    removal_guard.require_identity(parent, folder.name, previous.identity)
                    return False
                if not pending.registration_removed or os.listdir(wrapper):
                    raise
                cleanup.require_no_process_use(folder.parent, (parent, wrapper))
                os.fsync(wrapper)
            else:
                if removal_guard.identity(info) != previous.identity:
                    _restore_capture(parent, wrapper, pending)
                if not hold.moved_ctime:
                    raise _Unsafe("the checkout rename time is unavailable")

                guard = cleanup.read_cleanup_guard(frozenset({folder}), bounds)
                with guard.check(folder) as checked:
                    if removal_guard.identity(checked.info) != previous.identity or checked.parent_identity != hold.wrapper:
                        raise _Unsafe("the held checkout changed identity")
                    entries: dict[Path, cleanup.CleanupEntry] = {}
                    tree = cleanup.inspect_purge_tree(checked, entries, root_ctime=hold.original_ctime,
                                                        verify_attributes=True)
                    for path, entry in entries.items():
                        if entry.stamp.changed_ns > hold.moved_ctime:
                            raise _Unsafe(f"{path}: an entry changed after the hold rename")
                    if tree.git is not cleanup.CleanupGit.CHECKOUT or tree.fingerprint != previous.fingerprint:
                        raise _Unsafe("entries changed around the checkout rename")

                    def require_idle() -> None:
                        # Check use of the private hold before removal.
                        cleanup.require_no_process_use(folder.parent, (parent, wrapper, checked.parent))

                    if not pending.registration_removed:
                        require_idle()
                        return False
                    approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.SAVED_CHECKOUT)
                    cleanup.remove_reviewed_purge_entries(checked, approval, before_delete=require_idle)
        finally:
            os.close(wrapper)
        removal_guard.remove_checked_entry(parent, folder.parent, wrapper_info, compare_stamp=False)
        os.fsync(parent)
    _write_journal(journal, "hold removed")
    return True


_HOLD_SWEEP_RAN: ContextVar[bool | None] = ContextVar("hold_sweep_ran", default=None)


@contextmanager
def one_hold_sweep() -> Generator[None]:
    """Use one hold sweep across the events of a wrap."""
    token = _HOLD_SWEEP_RAN.set(False)
    try:
        yield
    finally:
        _HOLD_SWEEP_RAN.reset(token)


def _sweep_holds() -> None:
    ran = _HOLD_SWEEP_RAN.get()
    if ran:
        return
    if ran is False:
        _ = _HOLD_SWEEP_RAN.set(True)
    directory = _purge_folder()
    if not directory.is_dir():
        return
    _canonical(directory)
    with _journal_transaction():
        for journal in sorted(directory.glob("*.json")):
            folder, branch = journal, ""
            state = None
            try:
                state = _read_transaction(journal)
                if state is None:
                    raise _Damaged(f"{journal}: the purge transaction disappeared")
                folder, branch = state.generation.held_folder(), state.generation.branch
                pending = state.purge
                if pending is None or pending.hold is None or pending.hold.removed:
                    continue
                if _check_hold(journal, pending):
                    _end_report(folder, branch, 0, "Removed the held checkout.")
            except (OSError, ValueError, RuntimeError, removal_guard.Refused) as error:
                with suppress(OSError, ValueError):
                    if state is None:
                        state = _read_journal(journal, lambda stream: _decode_transaction(journal, stream, header_only=True),
                                              observe=True)
                    if state is not None:
                        folder, branch = state.generation.held_folder(), state.generation.branch
                        if not _present(folder) and _present(state.generation.original):
                            folder = state.generation.original
                _end_report(folder, branch, 0, f"Kept the checkout from the purge transaction. {error}")
                if branch:
                    _notice_unsafe_hold(journal, folder, branch, str(error))


def _notice_unsafe_hold(journal: Path, folder: Path, branch: str, reason: str) -> None:
    heading = _end_heading(folder, branch, 0)
    message = f"{heading} needs review before worktree removal.\n{reason}"
    try:
        sent = subprocess.run(session_send.send_argv("--to", "bob", "--from", "worktree purge",
                              "--text", message, "--key", f"worktree-hold:{journal.stem}", "--once-per-key"),
                              capture_output=True, text=True, check=False, timeout=send_budget.seconds())
        if sent.returncode not in (0, 1):
            raise _Unsafe(failure_detail(sent))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _end_report(folder, branch, 0, f"Could not send the unsafe-folder message. {error}")


def _finish(record: WorktreeRecord, pending_path: Path, pending: _Pending, checkout: Path,
            output: Path, root: Path, claim: int | None,
            leases: list[build_folders.FolderRemovalLease],
            staged: Callable[[Path, Path], None]) -> PurgedWorktree:
    paths = checkout, output, pending.registration
    if any(_present(path) for path in paths):
        raise _Unsafe("a checked path is still present")
    for parent in dict.fromkeys(path.parent for path in paths):
        with suppress(FileNotFoundError):
            sync_folder(parent)
    if not pending.registration_removed:
        _write_journal(pending_path, "registration removed")
    claim_file = _claim_file(output, root)
    names = tuple(path for path in (*_sidecar_names(checkout), *_sidecar_names(output), claim_file)
                  if path not in _transient_sidecars(leases))
    _check_sidecars(names, _sidecar_proofs(leases, claim_file, claim), pending.sidecars)
    for lease in leases:
        if not isinstance(lease, build_folders.HeldFolderRemovalLease):
            continue
        _canonical(lease.folder.parent)
        if not build_folder_lock.parent_current(lease.folder, lease.directory):
            raise _Unsafe(f"{lease.folder}: the lease parent changed")
        for path in _sidecar_names(lease.folder):
            if (expected := pending.sidecars.get(path)) is None:
                continue
            try:
                before = os.stat(path.name, dir_fd=lease.directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if _sidecar_stamp(before) != expected:
                raise _Unsafe(f"{path}: the lease sidecar changed")
            removal_guard.remove_checked_entry(lease.directory, path, before, staged=staged)
            os.fsync(lease.directory)
    if claim is not None:
        if not _remove_claim(output, root, claim, pending.sidecars[claim_file], staged=staged):
            raise _Unsafe("the output claim lock changed")
    saved_path = worktrees.record_file(checkout)
    saved = checkout_record_with_generation(checkout)
    if saved is not None:
        if saved != record:
            raise _Unsafe("the saved worktree record changed")
        saved_path.unlink()
    with suppress(FileNotFoundError):
        sync_folder(saved_path.parent)
    _write_journal(pending_path, "done")
    proven = _read_pending(pending_path)
    if proven is None:
        raise _Damaged("the completed purge plan is missing")
    return PurgedWorktree(*_prove_removed(proven),
                         proven.held_folder() if proven.hold and not proven.hold.removed else None)


def _recorded_removals(pending: _Pending) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    completed: dict[Path, None] = {}
    captures: list[Path] = []
    for original, capture in pending.removals:
        if capture is None:
            completed[original] = None
        elif _present(capture):
            captures.append(capture)
        elif not _present(original):
            completed[original] = None
    return tuple(completed), tuple(captures)


def _prove_removed(pending: _Pending) -> tuple[Path, Path, Path]:
    paths = pending.original, pending.assigned_output, pending.registration
    if (not pending.done or not pending.registration_removed or any(_present(path) for path in paths)
            or _present(worktrees.record_file(pending.original))
            or removal_guard.identity(pending.registration.parents[1].lstat()) != pending.common
            or _recorded_removals(pending)[1]):
        raise _Unsafe("the checkout removal is not confirmed")
    return paths


def _pending_result(paths: tuple[Path, ...], reasons: tuple[str, ...], pending: _Pending,
                    removed: tuple[Path, ...] = ()) -> WorktreePurgePending:
    kept = tuple(path for path in paths if _present(path))
    try:
        if pending.hold is not None and _present(folder := pending.held_folder()):
            kept = (*kept, folder)
        recorded, captured = _recorded_removals(pending)
    except (OSError, ValueError) as error:
        return WorktreePurgePending(kept, (*reasons, str(error)), removed)
    return WorktreePurgePending((*kept, *captured), (*reasons, *(f"kept at {path}" for path in captured)),
                                tuple(dict.fromkeys((*recorded, *removed))))


def _purge(record: WorktreeRecord, reason: EndReason, checkout: Path,
           layout: RecordedWorktreeOutput, stack: ExitStack, mode: PurgeMode,
           status: list[_CommitStatus]) -> PurgeResult:
    repo = Path(record.repo)
    output = layout.output
    findings = _Findings()
    _canonical(repo)
    _canonical(checkout)
    if str(checkout) != record.path or str(repo) != record.repo or record.stage is not MakeStage.DONE:
        raise _Unsafe("the saved worktree path or creation state is invalid")
    if checkout == repo or not record.branch:
        raise _Unsafe("expected a linked checkout with a recorded branch")
    repository = git_files.at(repo)
    common = repository.common_dir
    _canonical(common)
    if repository.git_dir != common or common != repo / ".git" or worktrees.paths_overlap(common, checkout):
        raise _Unsafe("the saved repository must name the main checkout")
    production_doc.require_removable_checkout(checkout, repo, record.branch)

    _canonical(output)
    root = build_folders.build_root()
    _canonical(root)
    checked_output = worktrees.checked_output(layout)
    word = build_folders.repo_word(repo)
    if checked_output != build_folders.output_path(word, layout.unit, layout.short_name):
        raise _Unsafe("the assigned output belongs to a different repository")
    if worktrees.paths_overlap(checkout, output) or worktrees.paths_overlap(repo, output):
        raise _Unsafe("the assigned output overlaps a checkout or repository")
    _managed_mac_paths(Path.home().resolve(), (checkout, output, common))
    bounds = cleanup.PurgeCleanupBounds(Path.home().resolve(), root, frozenset({word}), assigned_output=output)
    points = removal_guard.platform_mount_points()
    _clear_mounts((checkout, output), points)
    for path in (checkout, output):
        if bounds.protects(path):
            raise _Unsafe(f"{path}: protected path")
    key = _record_key(record)
    journal = None
    if mode is PurgeMode.REMOVE:
        _canonical(_purge_folder())
        journal = _pending_file(key)
    pending = _read_pending(journal) if journal is not None else None
    pending_path = journal or _purge_folder() / f"{key}-{key[:32]}.json"
    saved = checkout_record_with_generation(checkout)
    if mode is PurgeMode.REMOVE and journal is None and _present(_purge_folder() / worktrees.record_file(checkout).name):
        raise _Unsafe("an earlier purge journal requires review")
    if pending is not None and (pending.original, pending.branch, pending.assigned_output) != (checkout, record.branch, output):
        raise _Unsafe("the purge transaction names a different checkout or branch")
    if pending is not None and pending.common != removal_guard.identity(repository.common_dir_status):
        raise _Unsafe("the saved Git repository changed")
    if pending is not None and pending.registration.parent != common / "worktrees":
        raise _Unsafe("the saved registration is outside the exact Git repository")
    if pending is not None and pending.done:
        status.append(_CommitStatus(outside_main=0))
        return PurgedWorktree(*_prove_removed(pending),
                             pending.held_folder() if pending.hold and not pending.hold.removed else None)

    if pending is not None and (hold := pending.hold) is not None and not hold.removed:
        folder = pending.held_folder()
        if (not hold.moved_ctime and (_present(folder) or not _present(checkout))
                or hold.moved_ctime and _present(checkout)):
            raise _Unsafe("the checkout hold is incomplete or the original path is occupied")
        if hold.moved_ctime and not _present(folder):
            raise _Unsafe(f"{folder}: the held checkout disappeared")
        if _present(folder) and (not isinstance(pending.checkout, _TreeProof)
                                 or removal_guard.identity(folder.lstat()) != pending.checkout.identity
                                 or removal_guard.identity(folder.parent.lstat()) != hold.wrapper):
            raise _Unsafe(f"{folder}: the held checkout changed identity")

    initial = {path: removal_guard.identity(path.lstat()) for path in (checkout, output) if _present(path)}
    assigned = worktrees.assigned_output_identity(checkout, output) if pending is None else None
    if pending is None and assigned is None:
        findings.review.append(f"{output}: cannot prove the saved output token")
    registration = _registration(checkout, repository, record.branch, bounds, pending)
    if saved != record and (saved is not None or pending is None):
        raise _Unsafe("the saved worktree record changed or is missing")
    entry = registration.git_dir if registration is not None else pending.registration if pending is not None else None
    if entry is None or pending is not None and pending.registration != entry:
        raise _Unsafe("the Git worktree registration changed")
    _canonical(entry)
    _managed_mac_paths(bounds.home, (entry,))
    _mounts_for(checkout, output, entry, bounds, points)
    if _present(checkout):
        target = checkout / "target"
        if not target.is_symlink() or target.readlink() != output:
            findings.review.append(f"{target}: the link does not match the assigned output")
    paths = checkout, output, entry
    if pending is not None and _recorded_removals(pending)[1]:
        return _pending_result(paths, ("a captured entry needs review",), pending)
    if registration is not None:
        initial[entry] = removal_guard.identity(registration.git_dir_status)
    guard = cleanup.read_cleanup_guard(frozenset(paths), bounds, mount_reader=lambda: points)
    cleanup.require_safe_git_config(common, entry if registration is not None else common,
                                    checkout if registration is not None else repo, bounds)

    head = ""
    commits: tuple[str, frozenset[str]] = "", frozenset()
    try:
        commits = _registration_commits(repo, registration, findings)
        head = _git_landing(repo, record.branch, record.base, reason, findings, status, commits, mode=mode)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        findings.review.append(str(error))

    fds: list[int] = []
    leases: list[build_folders.FolderRemovalLease] = []
    marks = scratch.BusyMarkScope()
    claim: int | None = None
    sidecars: dict[Path, build_folders.SidecarIdentity] = {}
    names: tuple[Path, ...] = ()
    claim_file = _claim_file(output, root)
    if mode is PurgeMode.REMOVE:
        if _present(checkout) and not stack.enter_context(scratch.busy_locks(
                checkout, create=False, scope=marks, inherited_fds=fds)):
            findings.busy.append(f"{checkout}: a busy mark is held or unreadable")
        _canonical(claim_file)
        _claim_mounts(claim_file, root, points)
        try:
            claim = stack.enter_context(build_folders.build_folder_claim_lock(
                output, root, exclusive=True, create=pending is None))
            if claim is not None:
                with build_folder_lock.open_folder_parent(_claim_path(output, root), root, create=False) as parent:
                    _check_claim(output, root, claim, parent)
                fds.append(claim)
            elif pending is not None and output in initial:
                findings.busy.append(f"{output}: the saved claim lock is absent")
        except build_folders.BuildFolderClaimHeld as error:
            findings.busy.append(str(error))
        leases.extend(_lease(stack, path, fds, findings) for path in (checkout, output))
        transient = _transient_sidecars(leases)
        names = tuple(path for path in (*_sidecar_names(checkout), *_sidecar_names(output), claim_file)
                      if path not in transient)
        sidecars = _sidecar_proofs(leases, claim_file, claim)
        if pending is not None or not findings.busy:
            try:
                _check_sidecars(names, sidecars, pending.sidecars if pending is not None else sidecars)
            except _Unsafe as error:
                findings.review.append(str(error))
        if _present(output):
            cargo_locks = worktrees.hold_idle_target(output, stack)
            if isinstance(cargo_locks, str):
                findings.busy.append(cargo_locks)
            else:
                fds.extend(cargo_locks)
        if not staff.is_owner():
            findings.busy.append(f"the local purge cannot hold the staff lock on {staff.OWNER_MACHINE}")
    owner = _staff_findings(record, layout, reason, paths, findings)
    if registration is not None:
        _git_locks(registration, findings)
    process_folders = (output, entry)
    if pending is not None and pending.hold is not None and not pending.hold.removed:
        process_folders += (pending.held_folder().parent,)
    try:
        cleanup.require_no_process_use(checkout, fds, other_folders=process_folders)
    except removal_guard.ChangedEntry as error:
        findings.busy.append(str(error))

    targets: list[removal_guard.CleanupTarget] = []
    proofs: dict[Path, _TreeProof] = {}
    trees: dict[Path, cleanup.CleanupTree] = {}
    for path, previous in zip((output, checkout, entry), (pending.output, pending.checkout, pending.entry)
                              if pending is not None else (None, None, None), strict=True):
        if not _present(path):
            continue
        if path == entry and registration is None:
            findings.review.append("a replacement occupies the Git registration")
            continue
        try:
            target, tree, proof = _snapshot(stack, guard, path, checkout=registration if path != output else None,
                                            registration=path == entry,
                                            verify_attributes=mode is PurgeMode.REMOVE and path == checkout)
        except cleanup.GitCleanupRefused as error:
            findings.busy.append(str(error))
            continue
        except (OSError, ValueError, removal_guard.Refused) as error:
            findings.review.append(str(error))
            continue
        targets.append(target)
        fds.append(target.checked.parent)
        proofs[path] = proof
        trees[path] = tree
        if proof.identity != initial.get(path):
            findings.review.append(f"{path}: the directory changed during the check")
        if path == output and assigned is not None and (
                (assigned.folder.device, assigned.folder.inode) != proof.identity
                or not assigned.matches(output, parent=target.checked.parent)):
            findings.review.append(f"{output}: cannot prove the saved output token")
        if pending is not None and proof != previous:
            findings.review.append(f"{path}: the tree changed after the pending purge was saved")
        try:
            cleanup.require_no_live_leases(path, tree, cleanup.LeasePidCheck.MATCH_START)
        except removal_guard.ChangedEntry as error:
            findings.busy.append(f"{path}: {error}")
    for path in initial.keys() - proofs.keys():
        if not _present(path):
            findings.review.append(f"{path}: disappeared during the check")
    for path in (checkout, output):
        if not _present(path):
            try:
                use = cleanup.keep_for_lease(path)
                if isinstance(use, removal_guard.Kept):
                    findings.busy.append(f"{path}: {use.reason}")
            except OSError as error:
                findings.busy.append(str(error))

    if registration is not None:
        try:
            _git_changes(registration, repo, record.branch, findings, reason=reason, owner=owner, mode=mode)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            findings.review.append(str(error))
    if findings.review or findings.busy:
        result = findings.result(tuple(path for path in paths if _present(path)))
        assert result is not None
        if pending is not None:
            return _pending_result(paths, result.reasons, pending)
        return result

    if mode is PurgeMode.REPORT:
        cleanup.check_protected_masks()
        return WorktreeIdleUnknown(paths, ("exclusive inspection requires removal mode",))

    def before_delete() -> None:
        _mounts_for(checkout, output, entry, bounds, removal_guard.platform_mount_points())
        for path in paths:
            _canonical(path)
            if _present(path) != (path in proofs):
                raise _Unsafe(f"{path}: its presence changed before removal")
        if checkout in proofs:
            link = checkout / "target"
            if not link.is_symlink() or link.readlink() != output:
                raise _Unsafe(f"{link}: the link does not match the assigned output")
        if ((checkout_record_with_generation(checkout) != saved)
                or removal_guard.identity(common.lstat()) != removal_guard.identity(repository.common_dir_status)):
            raise _Unsafe("the saved record or Git repository changed before removal")
        production_doc.require_removable_checkout(checkout, repo, record.branch)
        current = _registration(checkout, repository, record.branch, bounds, pending)
        if current != registration or (current is not None and
                removal_guard.identity(current.git_dir_status) != proofs[entry].identity):
            raise _Unsafe("the Git registration changed before removal")
        final = _Findings()
        staff_path = staff.record_path().absolute()
        hold = BlockingIOError(f"staff lock held: {staff_path}.lock")
        try:
            staff_fd = stack.enter_context(build_folder_lock.hold_named_lock(
                staff_path, Path("/"), mode=fcntl.LOCK_SH, create=True, busy=hold, changed=hold))
        except BlockingIOError as error:
            raise _InUse(str(error)) from error
        if staff_fd is not None:
            fds.append(staff_fd)
        current_owner = _staff_findings(record, layout, reason, paths, final)
        if current is not None:
            _git_locks(current, final)
            _git_changes(current, repo, record.branch, final, reason=reason, owner=current_owner, mode=mode)
        if _registration_commits(repo, current, final) != commits:
            final.review.append("the Git registration commits changed before removal")
        if _git(repo, "rev-parse", "--verify", f"refs/heads/{record.branch}").strip() != head:
            final.review.append("the branch tip changed before removal")
        for lease in leases:
            if isinstance(lease, build_folders.HeldFolderRemovalLease) and (
                    not build_folder_lock.parent_current(lease.folder, lease.directory)
                    or not build_folder_lock.lock_current(lease.folder, lease.directory, lease.descriptor)):
                final.busy.append(f"{lease.folder}: the held lock changed before removal")
        _check_sidecars(names, _sidecar_proofs(leases, claim_file, claim),
                        pending.sidecars if pending is not None else sidecars)
        if claim is not None:
            with build_folder_lock.open_folder_parent(_claim_path(output, root), root, create=False) as parent:
                _check_claim(output, root, claim, parent)
        if _present(checkout) and not stack.enter_context(scratch.busy_locks(
                checkout, create=False, scope=marks, inherited_fds=fds)):
            final.busy.append(f"{checkout}: a busy mark is held or unreadable")
        for path, tree in trees.items():
            try:
                cleanup.require_no_live_leases(path, tree, cleanup.LeasePidCheck.MATCH_START)
            except removal_guard.ChangedEntry as error:
                final.busy.append(f"{path}: {error}")
        if final.review:
            raise _Unsafe("\n".join(final.review + final.busy))
        if final.busy:
            raise _InUse("\n".join(final.busy))
        try:
            # Hold the checkout by rename. A later purge checks process use and ctime before deletion.
            cleanup.require_no_process_use(checkout, fds, other_folders=process_folders)
        except removal_guard.ChangedEntry as error:
            raise _InUse(str(error)) from error
        for target in targets:
            target.checked.recheck()

    armed = pending is not None

    def arm() -> None:
        nonlocal pending, armed
        before_delete()
        if pending is None:
            pending = _Pending(key, removal_guard.identity(repository.common_dir_status), entry,
                               proofs.get(checkout), proofs.get(output), proofs[entry],
                               sidecars, pending_path.stem.rsplit("-", 1)[1], checkout, record.branch, output)
            try:
                _write_pending(pending_path, pending)
            except AtomicDurabilityUnconfirmed:
                armed = True
                raise
            armed = True

    def record_removal(original: Path, captured: Path | None = None) -> None:
        if pending is None:
            raise _Unsafe("the pending record was not saved")
        _write_journal(pending_path, [str(original), str(captured) if captured is not None else None])

    try:
        if targets:
            progress = removal_guard.RemovalProgress(record_removal, record_removal)

            def approved(target: removal_guard.CleanupTarget) -> removal_guard.CleanupTarget:
                def hold() -> None:
                    nonlocal pending
                    assert pending is not None
                    pending = _hold_checkout(target, pending_path, pending)

                assert isinstance(target.approval, removal_guard.ApprovedCleanup)
                approval = removal_guard.ApprovedPurgeCleanup(
                    target.approval.entries, target.approval.kind, progress,
                    hold if target.checked.path == checkout else None)
                return replace(target, approval=approval)

            first, *additional = map(approved, targets)
            assert isinstance(first.approval, removal_guard.ApprovedPurgeCleanup)
            cleanup.remove_reviewed_purge_entries(first.checked, first.approval, *additional, before_delete=arm)
        else:
            arm()
        if pending is None:
            raise _Unsafe("the pending record was not saved")
        return _finish(record, pending_path, pending, checkout, output, root, claim, leases, record_removal)
    except (_InUse, OSError, ValueError, RuntimeError, KeyboardInterrupt, removal_guard.Refused,
            production_doc.ProductionPathsError, subprocess.SubprocessError) as error:
        if armed and pending is not None:
            removed = error.deleted if isinstance(error, removal_guard.PartialCleanup) else ()
            with suppress(OSError, ValueError):
                state = _read_transaction(pending_path, observe=True)
                if state is not None and state.purge is not None:
                    pending = state.purge
            return _pending_result(paths, (str(error) or type(error).__name__,), pending, removed)
        if isinstance(error, _InUse):
            return WorktreeInUse(paths, (str(error),))
        return WorktreeNeedsReview(paths, (str(error),))


def purge_finished_worktree(record: WorktreeRecord, reason: EndReason, mode: PurgeMode) -> PurgeResult:
    """Check a finished pair and remove it in remove mode."""
    checkout = Path(record.path)
    if not isinstance(layout := record.layout, RecordedWorktreeOutput):
        return WorktreeNeedsReview((checkout,), ("the worktree has no assigned output",))
    paths = checkout, layout.output
    status: list[_CommitStatus] = []
    result: PurgeResult
    try:
        with ExitStack() as stack:
            if mode is PurgeMode.REMOVE:
                stack.enter_context(_journal_transaction())
            result = _purge(record, reason, checkout, layout, stack, mode, status)
    except worktrees.WorktreeMoveLockHeld as error:
        result = WorktreeInUse(paths, (str(error),))
    except (OSError, ValueError, RuntimeError, removal_guard.Refused,
            production_doc.ProductionPathsError, worktrees.Refused, subprocess.SubprocessError) as error:
        result = WorktreeNeedsReview(paths, (str(error),))
        if mode is PurgeMode.REMOVE:
            with suppress(OSError, ValueError):
                journal = _pending_file(_record_key(record), observe=True)
                if journal is not None:
                    result = WorktreePurgePending(paths, (str(error),))
                    state = _read_transaction(journal, observe=True)
                    if (state is not None and (pending := state.purge) is not None
                            and pending.registration.parent == Path(record.repo) / ".git/worktrees"):
                        result = _pending_result((*paths, pending.registration), (str(error),), pending)
    return replace(result, outside_main=status[-1].outside_main, on_destination=status[-1].on_destination) if status else result


@dataclass(frozen=True)
class CheckpointSource:
    checkout: Path
    branch: str
    commit: str
    unit: staff.StaffId


@dataclass(frozen=True)
class CheckpointPublication:
    """Retry pending ends on main. Discover new ends only with source proof."""

    repo: Path
    reason: PublishedCheckpoint
    sources: tuple[CheckpointSource, ...] = ()
    previous: str = ""


@dataclass(frozen=True)
class Retirement:
    repo: Path
    reason: UnitRetirement
    primary: Path
    primary_ready: bool = True


@dataclass(frozen=True)
class Nightly:
    """Retry the end records on this machine."""


type EndEvent = CheckpointPublication | Retirement | Nightly


@dataclass(frozen=True)
class EndResults:
    mode: PurgeMode | PolicyUnavailable
    results: dict[Path, PurgeResult]


@dataclass(frozen=True)
class _PendingEnd:
    record: WorktreeRecord
    reason: EndReason
    saved_at: float


def _end_folder() -> Path:
    return state_folder().parent / "ends"


def _end_file(record: WorktreeRecord) -> Path:
    return _end_folder() / f"{_record_key(record)}.json"


def _read_end(path: Path) -> _PendingEnd:
    _canonical(path)
    record = read_record_with_generation(path)
    if _end_file(record) != path:
        raise _Unsafe(f"{path}: the end record identity does not match")
    decoded = cast(object, json.loads(path.read_text()))
    if isinstance(decoded, dict):
        fields = cast(dict[str, object], decoded)
        saved_at, end = fields.get("saved_at"), fields.get("end")
        if isinstance(saved_at, (int, float)) and 0 < saved_at < float("inf") and isinstance(end, dict):
            reason = cast(dict[str, object], end)
            match reason:
                case {"destination": str(destination), "tip": str(tip), "unit": str(unit), "source": str(source)}:
                    if _oid(tip) and (not source or _oid(source)):
                        return _PendingEnd(record, PublishedCheckpoint(destination, tip, unit, source), saved_at)
                case {"unit": str(unit), "session": str(session)} if unit:
                    return _PendingEnd(record, UnitRetirement(unit, session), saved_at)
                case {"unit": str(unit)} if unit and len(reason) == 1:
                    return _PendingEnd(record, UnitRetirement(unit), saved_at)
                case _:
                    pass
    raise _Unsafe(f"{path}: invalid end record")


def _write_end(path: Path, pending: _PendingEnd, *, create: bool = False) -> None:
    fields = asdict(pending.record)
    fields["stage"] = pending.record.stage.value
    del fields["layout"]
    if isinstance(layout := pending.record.layout, RecordedWorktreeOutput):
        fields.update(unit=layout.unit, short_name=layout.short_name, output=str(layout.output))
    reason = ({"unit": pending.reason.unit, "session": pending.reason.session}
              if isinstance(pending.reason, UnitRetirement) else asdict(pending.reason))
    fields.update(end=reason, saved_at=pending.saved_at)
    text = json.dumps(fields) + "\n"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _canonical(path.parent)
    if create:
        if create_text_atomic(path, text):
            _sync_state_folders(path.parent)
    else:
        write_text_atomic(path, text, new_file_mode=0o600)
        _sync_state_folders(path.parent)


def _sync_evidence(path: Path) -> None:
    _canonical(path)
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise _Damaged(f"{path}: invalid evidence file")
            os.fsync(descriptor)
            _sync_state_folders(path.parent)
            if cleanup.entry_stamp(before) != cleanup.entry_stamp(path.lstat()):
                raise _Damaged(f"{path}: the evidence changed during sync")
        finally:
            os.close(descriptor)
    except OSError as error:
        raise _durability_unknown(path, error) from error


def _pending_ends(repo: Path | None) -> dict[Path, _PendingEnd]:
    pending: dict[Path, _PendingEnd] = {}
    for path in sorted(_end_folder().glob("*.json")):
        try:
            saved = _read_end(path)
        except (OSError, ValueError) as error:
            _end_report(path, "", None, f"kept the end record: {error}")
            continue
        if repo is None or Path(saved.record.repo) == repo:
            pending[path] = saved
    return pending


def _published_source(repo: Path, record: WorktreeRecord, event: CheckpointPublication) -> PublishedCheckpoint | None:
    tip = event.reason.tip
    if event.sources:
        for source in event.sources:
            if (source.checkout == Path(record.path) and source.branch == record.branch and _oid(source.commit)
                    and not _git(repo, "rev-list", "-n", "1", source.commit, "--not", tip).strip()):
                return replace(event.reason, unit=source.unit, source=source.commit)
        return None
    if not _oid(event.previous) or event.previous == tip or not _oid(record.base):
        return None
    head = _git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{record.branch}^{{commit}}").strip()
    if (not _git(repo, "rev-list", "-n", "1", head, "--not", tip).strip()
            and _git(repo, "rev-list", "-n", "1", head, "--not", event.previous, record.base).strip()):
        return replace(event.reason, source=head)
    return None


def _new_ends(repo: Path, event: CheckpointPublication | Retirement) -> dict[Path, _PendingEnd]:
    if isinstance(event, CheckpointPublication) and not (event.sources or _oid(event.previous)):
        return {}
    membership = staff.authority_snapshot() if isinstance(event, Retirement) else None
    pending: dict[Path, _PendingEnd] = {}
    for file in sorted(state_folder().glob("*.json")):
        path = file
        branch = ""
        try:
            record = read_record_with_generation(file)
            path, branch = Path(record.path), record.branch
            if file != worktrees.record_file(path) or Path(record.repo) != repo or record.stage is not MakeStage.DONE:
                continue
            if isinstance(event, Retirement):
                assert membership is not None
                owner = _unit_owner(record, membership)
                if path != event.primary and (owner is None or event.reason.unit not in (owner.id, owner.name)):
                    continue
                reason = replace(event.reason, session=owner.current_session if owner is not None else "")
            elif (reason := _published_source(repo, record, event)) is None:
                continue
            pending[_end_file(record)] = _PendingEnd(record, reason, time.time())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _end_report(path, branch, None, f"kept the worktree record: {error}")
    return pending


def _end_heading(path: Path, branch: str, count: int | None) -> str:
    branch = " ".join(branch.splitlines()) or "unknown"
    folder = " ".join(str(path).splitlines())
    return f"{folder} (branch {branch}, {count if count is not None else 'unknown'} commits not on origin/main)"


def _end_report(path: Path, branch: str, count: int | None, detail: str) -> None:
    print(f"Worktree purge: {_end_heading(path, branch, count)}. {' '.join(detail.splitlines())}", flush=True)


def _outside_main(record: WorktreeRecord, main_tips: dict[Path, str], mode: PurgeMode) -> int | None:
    repo = Path(record.repo)
    try:
        _canonical(repo)
        if git_files.at(repo).toplevel != repo or _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
            return None
        if repo not in main_tips:
            main_tips[repo] = _origin_tips(repo, UnitRetirement(""), mode=mode)["refs/heads/main"]
        return int(_git(repo, "rev-list", "--count", f"refs/heads/{record.branch}", "--not", main_tips[repo]))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _notice(pending: _PendingEnd, result: WorktreeNeedsReview) -> None:
    from scripts.production import producer_map

    record = pending.record
    membership = staff.authority_snapshot()
    reason = pending.reason
    owner = _unit_owner(record, membership, reason.unit if isinstance(reason, PublishedCheckpoint) else "")
    if owner is None:
        raise _Unsafe("the owning unit is unknown")
    mapping = producer_map.producer_for(owner.id, membership)
    if not isinstance(mapping, producer_map.MappedProducer):
        raise _Unsafe("the owning unit has no active producer")
    reasons = tuple(sorted(set(result.reasons)))
    key = f"worktree-purge:{_record_key(record)}:{hashlib.sha256(json.dumps(reasons).encode()).hexdigest()}"
    output = record.layout.output if isinstance(record.layout, RecordedWorktreeOutput) else "unassigned"
    heading = _end_heading(Path(record.path), record.branch, result.outside_main)
    message = "\n".join((
        f"{heading} needs review before worktree removal.",
        f"Machine {remote.local_machine()}. Unit {owner.name}. Build output {output}.",
        *(f"- {reason}" for reason in reasons),
        "Save the edits and new files. Publish the commits through the unit checkpoint to origin/main.",
        "Keep the folder until the next purge check.",
    ))
    sent = subprocess.run(session_send.send_argv("--to", f"staff:{mapping.producer.id}",
                          "--from", "worktree purge", "--text", message, "--key", key, "--once-per-key"),
                          capture_output=True, text=True, check=False, timeout=send_budget.seconds())
    if sent.returncode not in (0, 1):
        raise _Unsafe(failure_detail(sent))


def _result_detail(result: PurgeResult, defer: bool) -> str:
    if isinstance(result, PurgedWorktree):
        action = "Would remove" if isinstance(result, WorktreeWouldPurge) else "Removed"
        detail = (f"Held the checkout at {result.hold}. Removed output {result.output} and registration {result.registration}."
                  if result.hold is not None else
                  f"{action} the checkout, output {result.output}, and registration {result.registration}.")
    else:
        action = "Purge pending" if isinstance(result, WorktreePurgePending) else (
            "Idle status unknown" if isinstance(result, WorktreeIdleUnknown) else
            "In use" if isinstance(result, WorktreeInUse) else "Needs review")
        detail = f"{action}. {'. '.join(result.reasons)}"
    return f"Pending publication on origin/main. {detail}" if defer else detail


def retirement_journal(row: staff.StaffRow) -> Path:
    base = Path(os.environ.get("SHUTDOWN_STATE_DIR", str(Path.home() / ".local/state/shutdown")))
    return base / "retire-worktrees" / f"{row.id}.json"


@dataclass(frozen=True)
class RetirementReceipt:
    path: Path
    generation: CheckoutGeneration
    evidence: RetirementEvidence | None
    successor: str = ""
    legacy: bool = False
    plan: _Pending | None = None


def _decode_legacy_receipt(stream: BinaryIO) -> dict[str, object]:
    decoded = cast(object, json.load(stream))
    if not isinstance(decoded, dict):
        raise _Damaged("invalid retirement receipt")
    return cast(dict[str, object], decoded)


def _read_retirement(row: staff.StaffRow) -> RetirementReceipt | None:
    location = row.worktree
    if isinstance(location, staff.WorktreeUnfilled):
        return None
    if key := staff.worktree_generation(location):
        path = _pending_file(key)
        state = _read_transaction(path) if path is not None else None
        if path is None or state is None or state.generation.original != location.path:
            raise _Damaged(f"{location.path}: the checkout generation is unavailable")
        evidence = state.retirement
        if isinstance(location, staff.RemovedWorktree) and isinstance(location.branch, staff.ParkedBranch):
            if state.generation.branch != location.branch.value:
                raise _Damaged(f"{path}: the recorded retirement branch changed")
        if evidence is not None and (evidence.unit != row.id or evidence.session != row.current_session):
            raise _Damaged(f"{path}: the retirement belongs to another unit or session")
        if isinstance(location, staff.RemovedWorktree) and (evidence is None or not evidence.removed):
            raise _Damaged(f"{path}: the checkout generation has no completed retirement")
        return RetirementReceipt(path, state.generation, evidence, state.successor, plan=state.purge)
    path = retirement_journal(row)
    saved = _read_journal(path, _decode_legacy_receipt)
    if saved is None:
        return None
    match saved:
        case {"session": str(session), "worktree": str(checkout), "branch": str(branch), "checkout": str(repo),
              "config": str(config), "date": str(date), "pane_session": str(pane_session), "pane_id": str(pane_id),
              "pane_terminal": str(pane_terminal)} if (session == row.current_session and checkout == str(location.path)
                    and branch and Path(repo).is_absolute() and ".." not in Path(repo).parts
                    and "state" not in saved and "record" not in saved and "identity" not in saved):
            if isinstance(location, staff.RemovedWorktree) and isinstance(location.branch, staff.ParkedBranch):
                if branch != location.branch.value:
                    raise _Unsafe(f"{path}: the recorded retirement branch changed")
            owner = CheckoutGeneration("", location.path, branch, Path(repo), "", None)
            evidence = RetirementEvidence(str(row.id), session, config, date, pane_session, pane_id, pane_terminal,
                                          removed=isinstance(location, staff.RemovedWorktree))
            return RetirementReceipt(path, owner, evidence, legacy=True)
        case _:
            raise _Unsafe(f"{path}: unreadable or contradictory retirement receipt")


def read_durable_retirement(row: staff.StaffRow) -> RetirementReceipt | None:
    with _journal_transaction():
        return _read_retirement(row)


def _checkout_generation(key: str, path: Path, repo: Path, branch: str) -> CheckoutGeneration:
    identity = removal_guard.identity(path.lstat()) if _present(path) else None
    return CheckoutGeneration(key, path, branch, repo, key[:32], identity)


def _generation_path(owner: CheckoutGeneration) -> Path:
    return _pending_file(owner.record) or _purge_folder() / f"{owner.record}-{owner.ticket}.json"


def _verify_generation(saved: CheckoutGeneration, current: CheckoutGeneration) -> None:
    if ((saved.record, saved.original, saved.branch, saved.repo)
            != (current.record, current.original, current.branch, current.repo)
            or current.identity is not None and saved.identity is not None and current.identity != saved.identity):
        raise _Unsafe(f"{current.original}: the checkout generation changed")


def _save_generation(owner: CheckoutGeneration) -> tuple[Path, _Transaction]:
    path = _generation_path(owner)
    state = _read_transaction(path)
    if state is None:
        _write_generation(path, owner)
        return path, _Transaction(owner)
    _verify_generation(state.generation, owner)
    return path, state


def begin_retirement(row: staff.StaffRow, repo: Path, branch: str, evidence: RetirementEvidence) -> staff.StaffRow:
    return _begin_retirement(row, repo, branch, evidence)


def _begin_retirement(row: staff.StaffRow, repo: Path, branch: str, evidence: RetirementEvidence, *,
                      saved_end: WorktreeRecord | None = None) -> staff.StaffRow:
    location = row.worktree
    if not isinstance(location, staff.PresentWorktree) or not branch:
        raise _Unsafe("retirement requires the current checkout and branch")
    with staff.row_operation(str(row.id)), _journal_transaction():
        current = staff.authority_snapshot().by_id(row.id)
        if (current is None or current != row or not isinstance(current.worktree, staff.PresentWorktree)
                or staff.worktree_generation(current.worktree) != staff.worktree_generation(location)):
            raise _Unsafe(f"{location.path}: the staff worktree changed")
        record = checkout_record_with_generation(location.path)
        if saved_end is not None and record != saved_end:
            journal = _pending_file(_record_key(saved_end))
            if record is not None or _present(location.path) or journal is None or _read_pending(journal) is None:
                raise _Unsafe(f"{location.path}: the saved worktree record changed")
            record = saved_end
        if record is not None and (Path(record.repo) != repo or record.branch != branch):
            raise _Unsafe(f"{location.path}: the saved worktree record changed")
        key = _record_key(record) if record is not None else staff.worktree_generation(location)
        if not key:
            info = location.path.lstat()
            key = hashlib.sha256(repr((location.path, repo, branch, removal_guard.identity(info))).encode()).hexdigest()
        if staff.worktree_generation(location) and key != staff.worktree_generation(location):
            raise _Unsafe(f"{location.path}: the assigned checkout generation changed")
        path, state = _save_generation(_checkout_generation(key, location.path, repo, branch))
        if state.successor:
            raise _Unsafe(f"{path}: the checkout has a successor")
        _save_retirement_start(path, state, evidence)
        return staff.set_worktree_with_generation(row.id, staff.worktree_with_generation(location, key),
                                                  expected=location, expected_session=row.current_session)


def _save_retirement_start(path: Path, state: _Transaction, evidence: RetirementEvidence) -> None:
    if not evidence.unit or not evidence.session:
        raise _Unsafe(f"{path}: retirement requires a unit and session")
    saved = state.retirement
    if saved is None:
        _write_journal(path, ["retire", evidence.unit, evidence.session, evidence.config, evidence.date,
                               evidence.pane_session, evidence.pane_id, evidence.pane_terminal])
    elif (saved.unit, saved.session) != (evidence.unit, evidence.session):
        raise _Unsafe(f"{path}: retirement belongs to another unit or session")


def record_successor(row: staff.StaffRow, record: WorktreeRecord) -> str:
    path = Path(record.path)
    with _journal_transaction():
        if checkout_record_with_generation(path) != record:
            raise _Unsafe(f"{path}: the successor worktree record changed")
        predecessor = _read_retirement(row)
        previous = predecessor.generation.record if predecessor is not None else ""
        current = record.generation if isinstance(record, WorktreeGenerationRecord) else ""
        if predecessor is not None and predecessor.successor and predecessor.successor != current:
            raise _Unsafe("the checkout generation already names another successor")
        if (current and predecessor is not None and predecessor.evidence is None and current == previous
                and isinstance(row.worktree, staff.PresentWorktree)):
            _verify_generation(predecessor.generation,
                               _checkout_generation(current, path, Path(record.repo), record.branch))
            _sync_evidence(worktrees.record_file(path))
            return current
        if not current or current == previous:
            current = secrets.token_hex(32)
            worktrees.write_record(record_with_generation(record, current))
        _sync_evidence(worktrees.record_file(path))
        owner = _checkout_generation(current, path, Path(record.repo), record.branch)
        _ = _save_generation(owner)
        if predecessor is not None and not predecessor.legacy and not predecessor.successor:
            if (predecessor.evidence is None or not predecessor.evidence.removed
                    or (owner.original, owner.repo, owner.branch) !=
                       (predecessor.generation.original, predecessor.generation.repo, predecessor.generation.branch)
                    or owner.identity is None or owner.identity == predecessor.generation.identity):
                raise _Damaged("the successor does not match the retired checkout")
            _write_journal(predecessor.path, ["successor", owner.record])
    return owner.record


def _retirement_completion_row(row: staff.StaffRow, key: str) -> staff.PresentWorktree | staff.RemovedWorktree:
    membership = staff.authority_snapshot()
    current = membership.by_id(row.id)
    if (current is None or current.current_session != row.current_session or current.worktree != row.worktree
            or isinstance(location := current.worktree, staff.WorktreeUnfilled)
            or staff.worktree_generation(location) != key or os.path.lexists(location.path)):
        raise _Unsafe("the staff retirement evidence changed")
    try:
        _ = _prove_stopped(membership, current)
    except _InUse as error:
        raise ValueError(str(error)) from error
    return location


def _legacy_removal_proof(location: staff.RemovedWorktree, repo: Path, branch: str, *,
                          require_absent_refs: bool) -> None:
    if not branch or location.branch != staff.ParkedBranch(branch):
        raise _Unsafe("the recorded retirement branch changed")
    for path in _end_folder().glob("*.json"):
        pending = _read_end(path)
        if isinstance(pending.reason, UnitRetirement) and Path(pending.record.path) == location.path:
            raise _Unsafe("the retirement generation is unavailable")
    for journal in _purge_folder().glob("*.json"):
        state = _read_transaction(journal)
        if state is None or state.generation.original == location.path:
            raise _Unsafe("the retirement generation is unavailable")
    if f"worktree {location.path}" in _git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
        raise _Unsafe("the checkout removal is not confirmed")
    tips = _origin_tips(repo, PublishedCheckpoint(branch, ""), mode=PurgeMode.REMOVE)
    main = tips["refs/heads/main"]
    local = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", accepted=(0, 1)).strip()
    if any(tip and (require_absent_refs or not _contains(repo, main, tip))
           for tip in (local, tips.get(f"refs/heads/{branch}"))):
        raise _Unsafe(f"{branch}: branch removal is not confirmed")


def _complete_retirement(row: staff.StaffRow, branch: str, *, repo: Path, record: WorktreeRecord | None = None,
                         already_removed: bool = False, remote_completion: bool = False) -> RetirementReceipt | None:
    """Prove removal and publish the retirement under the staff and move locks."""
    key = staff.worktree_generation(row.worktree) if not isinstance(row.worktree, staff.WorktreeUnfilled) else ""
    with staff.row_operation(str(row.id)), _journal_transaction():
        location = _retirement_completion_row(row, key)
        receipt = _read_retirement(row)
        if not key:
            if not already_removed or not isinstance(location, staff.RemovedWorktree):
                raise _Unsafe("retirement completion requires a checkout generation")
            if receipt is not None and worktrees.main_checkout(receipt.generation.repo) != repo:
                raise _Unsafe("the retirement receipt names a different repository")
            _legacy_removal_proof(location, repo, branch, require_absent_refs=remote_completion)
            removed = location
        else:
            if (receipt is None or receipt.legacy or (evidence := receipt.evidence) is None
                    or receipt.successor or receipt.generation.branch != branch or receipt.generation.repo != repo
                    or (plan := receipt.plan) is None):
                raise _Damaged("the retirement generation is unavailable")
            _ = _prove_removed(plan)
            if record is not None and (not isinstance(record.layout, RecordedWorktreeOutput)
                                       or record.layout.output != plan.assigned_output or _record_key(record) != key):
                raise _Unsafe("the retirement and end record name different assignments")
            if already_removed and not evidence.removed:
                raise _Unsafe("the retirement completion is pending")
            if not evidence.removed:
                _write_journal(receipt.path, ["retired", True])
                receipt = replace(receipt, evidence=replace(evidence, removed=True, retains_branch=True))
            removed = staff.worktree_with_generation(
                staff.RemovedWorktree(location.machine, location.path, staff.ParkedBranch(branch)), key)
        _ = staff.set_worktree_with_generation(row.id, removed, expected=location,
                                               expected_session=row.current_session)
        if remote_completion and receipt is not None and receipt.legacy:
            receipt.path.unlink()
            _sync_state_folders(receipt.path.parent)
        return receipt


def _clear_end(path: Path) -> None:
    path.unlink(missing_ok=True)
    if path.parent.is_dir():
        _sync_state_folders(path.parent)


def confirm_retirement(row: staff.StaffRow, branch: str, *, repo: Path,
                       remote_completion: bool = False) -> RetirementReceipt | None:
    """Confirm durable retirement before reporting an already removed worktree."""
    if not isinstance(location := row.worktree, staff.RemovedWorktree):
        raise _Unsafe("retirement completion requires a removed worktree")
    key = staff.worktree_generation(location)
    if not key:
        return _complete_retirement(row, branch, repo=repo, already_removed=True, remote_completion=remote_completion)
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise _Unsafe("the retirement generation is unavailable")
    path = _end_folder() / f"{key}.json"
    with _end_lock(path), staff.row_operation(str(row.id)):
        try:
            pending = _read_end(path)
        except FileNotFoundError:
            pending = None
        if pending is not None and (not isinstance(reason := pending.reason, UnitRetirement)
                or reason.unit not in (row.id, row.name)
                or reason.session and reason.session != row.current_session
                or Path(pending.record.path) != location.path or pending.record.branch != branch):
            raise _Unsafe(f"{path}: the end record does not match the retirement")
        receipt = _complete_retirement(row, branch, repo=repo, record=pending.record if pending is not None else None,
                                       already_removed=True, remote_completion=remote_completion)
        _clear_end(path)
        return receipt


def _retry_retirement(record: WorktreeRecord, reason: UnitRetirement) -> staff.StaffRow | None:
    owner = _unit_owner(record, staff.authority_snapshot())
    if owner is not None and (reason.unit in (owner.id, owner.name)
                             and (not reason.session or owner.current_session == reason.session)
                             and (isinstance(owner.worktree, staff.RemovedWorktree)
                                  or isinstance(owner.worktree, staff.PresentWorktree)
                                  and reason.session)):
        return owner
    return None


def _prepare_end_retirement(owner: staff.StaffRow, record: WorktreeRecord) -> staff.StaffRow:
    if not staff.is_owner():
        raise _InUse(f"the local purge cannot hold the staff lock on {staff.OWNER_MACHINE}")
    _ = _prove_stopped(staff.authority_snapshot(), owner)
    if isinstance(lock := staff.worktree_write_lock_status(), staff.StaffWorktreeWriteLockHeld):
        raise _InUse(f"staff lock held: {lock.lock}")
    return _begin_retirement(owner, Path(record.repo), record.branch,
                             RetirementEvidence(str(owner.id), owner.current_session), saved_end=record)


def _contains(repo: Path, tip: str, source: str) -> bool:
    return not _git(repo, "rev-list", "-n", "1", source, "--not", tip).strip()


def _applicable_end(saved: PublishedCheckpoint, reason: PublishedCheckpoint, record: WorktreeRecord) -> bool:
    repo = Path(record.repo)
    if reason.tip != saved.tip and not _contains(repo, reason.tip, saved.tip):
        if _contains(repo, saved.tip, reason.tip):
            return False
        raise _Unsafe("the saved and incoming publications are incomparable")
    if saved.destination == "main" and reason.destination != "main":
        return False
    head = f"refs/heads/{record.branch}"
    if not reason.source or not _contains(repo, head, reason.source) or not _contains(repo, reason.tip, reason.source):
        return False
    if not saved.source:
        return True
    if not _contains(repo, reason.tip, saved.source):
        return False
    if reason.source == saved.source:
        return reason.tip != saved.tip or (reason.destination == "main" and saved.destination != "main")
    return not (_contains(repo, head, saved.source) and _contains(repo, saved.source, reason.source))


def _save_end(path: Path, candidate: _PendingEnd) -> _PendingEnd:
    reason, record = candidate.reason, candidate.record
    try:
        saved = _read_end(path)
    except FileNotFoundError:
        if (isinstance(reason, PublishedCheckpoint) and reason.source
                and not _contains(Path(record.repo), f"refs/heads/{record.branch}", reason.source)):
            raise _Unsafe("the branch no longer contains the recorded source commit")
        _write_end(path, candidate)
        return candidate
    if reason == saved.reason:
        _sync_evidence(path)
        return saved
    if isinstance(reason, PublishedCheckpoint):
        if isinstance(saved.reason, UnitRetirement) or not _applicable_end(saved.reason, reason, record):
            _sync_evidence(path)
            return saved
        reason = replace(reason, unit=reason.unit or saved.reason.unit)
        if reason.source == saved.reason.source:
            candidate = replace(candidate, saved_at=saved.saved_at)
    updated = replace(candidate, reason=reason)
    _write_end(path, updated)
    return updated


def _publication_folder() -> Path:
    return _end_folder().parent / "publications"


type _PublicationRow = tuple[str, str, str, str, str, str]


def _publication_rows(receipt: Path) -> set[_PublicationRow]:
    _canonical(receipt)
    text = receipt.read_text()
    decoded = cast(object, json.loads(text))
    if (receipt.stem.rsplit("-", 1)[-1] != hashlib.sha256(text.encode()).hexdigest()
            or not isinstance(decoded, list)):
        raise _Unsafe(f"{receipt}: invalid publication receipt")
    rows: set[_PublicationRow] = set()
    for row in cast(list[object], decoded):
        match row:
            case [str(key), str(checkout), str(destination), str(tip), str(unit), str(source)] if (
                    re.fullmatch(r"[a-f0-9]{64}", key) and _oid(tip) and _oid(source)):
                rows.add((key, checkout, destination, tip, unit, source))
            case _:
                raise _Unsafe(f"{receipt}: invalid publication source")
    return rows


def _save_publication(candidates: dict[Path, _PendingEnd]) -> Path | None:
    rows: set[_PublicationRow] = set()
    for path, candidate in candidates.items():
        reason = candidate.reason
        assert isinstance(reason, PublishedCheckpoint)
        rows.add((path.stem, candidate.record.path, reason.destination, reason.tip, reason.unit, reason.source))
    if not rows:
        return None
    tip = next(iter(rows))[3]
    text = json.dumps(sorted(rows)) + "\n"
    folder = _publication_folder()
    _canonical(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for receipt in folder.glob(f"{tip}-*.json"):
        try:
            if not rows <= _publication_rows(receipt):
                continue
        except (FileNotFoundError, ValueError):
            continue
        _sync_evidence(receipt)
        return receipt
    receipt = folder / f"{tip}-{hashlib.sha256(text.encode()).hexdigest()}.json"
    _ = create_text_atomic(receipt, text)
    if rows != _publication_rows(receipt):
        raise _Damaged(f"{receipt}: the publication differs from the saved source rows")
    _sync_evidence(receipt)
    return receipt


@contextmanager
def _end_lock(path: Path) -> Generator[None]:
    _canonical(path.parent)
    busy = BlockingIOError("another end check is in progress")
    with build_folder_lock.hold_named_lock(
            path.with_suffix(".lock"), Path("/"), mode=fcntl.LOCK_EX, create=True, busy=busy, changed=busy):
        yield


def _replay_publication(receipt: Path) -> set[Path]:
    unresolved: set[Path] = set()
    try:
        rows = _publication_rows(receipt)
    except FileNotFoundError:
        return unresolved
    except (OSError, ValueError) as error:
        _end_report(receipt, "", None, f"Kept the publication receipt. {error}")
        return unresolved
    try:
        _sync_evidence(receipt)
        saved_at = receipt.stat().st_mtime
        if rows != _publication_rows(receipt):
            raise _Damaged(f"{receipt}: the publication changed during sync")
        for key, checkout, destination, tip, unit, source in sorted(rows):
            branch = ""
            path = _end_folder() / f"{key}.json"
            reason = PublishedCheckpoint(destination, tip, unit, source)
            try:
                with _end_lock(path):
                    record = checkout_record_with_generation(Path(checkout))
                    if record is None or _record_key(record) != key:
                        saved = _read_end(path)
                        if (saved.record.path != checkout
                                or isinstance(saved.reason, PublishedCheckpoint) and saved.reason != reason):
                            raise _Damaged(f"{path}: the end record does not cover this publication")
                        _sync_evidence(path)
                        continue
                    branch = record.branch
                    _ = _save_end(path, _PendingEnd(record, reason, saved_at))
            except (OSError, ValueError, worktrees.Refused, subprocess.SubprocessError) as error:
                unresolved.add(path)
                _end_report(Path(checkout), branch, None, f"Publication pending. {error}")
        if not unresolved:
            receipt.unlink(missing_ok=True)
            _sync_state_folders(receipt.parent)
    except (OSError, ValueError, worktrees.Refused) as error:
        unresolved.update(_end_folder() / f"{key}.json" for key, *_ in rows)
        _end_report(receipt, "", None, f"Kept the publication receipt. {error}")
    return unresolved


def _end_one(path: Path, candidate: _PendingEnd, event: EndEvent, mode: PurgeMode,
             unused_days: int, main_tips: dict[Path, str]) -> PurgeResult:
    record = candidate.record
    checkout = Path(record.path)
    defer = (isinstance(event, CheckpointPublication) and event.reason.destination != "main")
    effective_mode = PurgeMode.REPORT if defer else mode
    result: PurgeResult
    with ExitStack() as stack:
        if effective_mode is PurgeMode.REMOVE:
            stack.enter_context(_end_lock(path))
            pending = (_save_end(path, candidate) if isinstance(event, Retirement) else _read_end(path))
            _sync_evidence(path)
        else:
            pending = candidate
        reason = pending.reason
        retry = not isinstance(event, Retirement) and isinstance(reason, UnitRetirement)
        owner = (_retry_retirement(record, reason)
                 if isinstance(reason, UnitRetirement) and (retry or effective_mode is PurgeMode.REMOVE) else None)
        if retry and owner is None:
            result = WorktreeInUse((checkout,), ("the unit retirement is no longer confirmed",))
        else:
            try:
                if (effective_mode is PurgeMode.REMOVE and owner is not None
                        and not isinstance(owner.worktree, staff.WorktreeUnfilled)
                        and owner.worktree.path == checkout):
                    stack.enter_context(staff.row_operation(str(owner.id)))
                    if isinstance(owner.worktree, staff.PresentWorktree):
                        owner = _prepare_end_retirement(owner, record)
                result = purge_finished_worktree(record, reason, effective_mode)
            except (_InUse, worktrees.WorktreeMoveLockHeld) as error:
                result = WorktreeInUse((checkout,), (str(error),))
        if result.outside_main is None:
            result = replace(result, outside_main=_outside_main(record, main_tips, effective_mode))
        # Report mode creates only the first end record for a publication to a branch other than main.
        if defer and mode is PurgeMode.REPORT and not _present(path):
            _write_end(path, candidate, create=True)
        if effective_mode is PurgeMode.REMOVE and removed_checkout(result, checkout):
            if (owner is not None and not isinstance(location := owner.worktree, staff.WorktreeUnfilled)
                    and location.path == checkout):
                _ = _complete_retirement(owner, record.branch, repo=Path(record.repo), record=record)
            _clear_end(path)
        _end_report(checkout, record.branch, result.outside_main, _result_detail(result, defer))
        if mode is PurgeMode.REMOVE and isinstance(result, WorktreeNeedsReview):
            overdue = isinstance(event, Nightly) and time.time() - pending.saved_at > unused_days * 86400
            commits_only = result.on_destination and all(item.startswith("commit not on origin/main: ")
                                                         for item in result.reasons)
            if not commits_only or overdue:
                try:
                    _notice(pending, result)
                except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
                    _end_report(checkout, record.branch, result.outside_main, f"Could not send the review message. {error}")
    return result


def end_finished_worktrees(event: EndEvent, *, policy: PurgeMode | PolicyUnavailable | None = None) -> EndResults:
    """Record a lifecycle end, then check each worktree the event covers."""
    mode = purge_policy() if policy is None else policy
    results: dict[Path, PurgeResult] = {}
    if isinstance(mode, PolicyUnavailable):
        folder = _end_folder() if isinstance(event, Nightly) else event.primary if isinstance(event, Retirement) else event.repo
        _end_report(folder, "", None, f"Worktree removal policy unavailable. {mode.reason}")
        return EndResults(mode, results)
    try:
        unused_days = (conf.read_or_repository("build_folders").whole("folders.unused_days")
                       if isinstance(event, Nightly) and mode is PurgeMode.REMOVE else 0)
        repo = None if isinstance(event, Nightly) else worktrees.main_checkout(event.repo)
        new = _new_ends(repo, event) if repo is not None and not isinstance(event, Nightly) else {}
        unresolved: set[Path] = set()
        if mode is PurgeMode.REMOVE:
            if isinstance(event, Nightly):
                for receipt in sorted(_publication_folder().glob("*.json")):
                    unresolved.update(_replay_publication(receipt))
            elif isinstance(event, CheckpointPublication):
                if (receipt := _save_publication(new)) is not None:
                    unresolved = _replay_publication(receipt)
        if isinstance(event, Nightly) or isinstance(event, CheckpointPublication) and event.reason.destination == "main":
            candidates = _pending_ends(repo)
        elif mode is PurgeMode.REMOVE and isinstance(event, CheckpointPublication):
            candidates = {path: saved for path, saved in _pending_ends(repo).items() if path in new}
        elif mode is PurgeMode.REMOVE:
            assert isinstance(event, Retirement)
            candidates = {path: pending for path, pending in _pending_ends(repo).items()
                          if isinstance(pending.reason, UnitRetirement) and pending.reason.unit == event.reason.unit}
        else:
            candidates = {}
        if mode is PurgeMode.REPORT or isinstance(event, Retirement):
            candidates.update(new)
        for path in unresolved:
            _ = candidates.pop(path, None)
        if isinstance(event, Retirement) and not event.primary_ready:
            candidates = {path: saved for path, saved in candidates.items() if Path(saved.record.path) != event.primary}
    except (OSError, ValueError, staff.StaffRefused, worktrees.Refused, subprocess.SubprocessError) as error:
        folder = _end_folder() if isinstance(event, Nightly) else event.repo
        _end_report(folder, "", None, f"Could not read worktree end records. {error}")
        return EndResults(mode, results)
    if mode is PurgeMode.REMOVE:
        try:
            _sweep_holds()
        except (OSError, ValueError, worktrees.Refused) as error:
            _end_report(_purge_folder(), "", None, f"Could not check held checkouts. {error}")
    main_tips: dict[Path, str] = {}
    for path, pending in candidates.items():
        record = pending.record
        checkout = Path(record.path)
        try:
            results[checkout] = _end_one(path, pending, event, mode, unused_days, main_tips)
        except (OSError, ValueError, RuntimeError, staff.StaffRefused, worktrees.Refused,
                removal_guard.Refused, subprocess.SubprocessError) as error:
            count = _outside_main(record, main_tips, PurgeMode.REPORT)
            results[checkout] = WorktreePurgePending((checkout,), (str(error),), outside_main=count)
            _end_report(checkout, record.branch, count, f"Purge pending. {error}")
    if isinstance(event, Nightly) and mode is PurgeMode.REMOVE:
        root = _end_folder()
        try:
            root = build_folders.build_root()
            for lock in remove_orphan_claim_locks(root):
                _end_report(lock, "none", 0, "Removed the orphan claim lock.")
        except (OSError, ValueError, worktrees.Refused, removal_guard.Refused) as error:
            _end_report(root, "none", 0, f"Could not check orphan claim locks. {error}")
    return EndResults(mode, results)


def _record_legacy_main(repo: Path, tip: str) -> None:
    mode = purge_policy()
    if isinstance(mode, PolicyUnavailable):
        _end_report(repo, "", None, f"Worktree removal policy unavailable. {mode.reason}")
    if mode is not PurgeMode.REMOVE:
        return
    sources: list[CheckpointSource] = []
    for item in cast(list[object], json.loads(os.environ["WORKTREE_PURGE_SOURCES"])):
        match item:
            case [str(checkout), str(branch), str(commit), str(unit)] if _oid(commit):
                sources.append(CheckpointSource(Path(checkout), branch, commit, staff.StaffId(unit)))
            case _:
                raise _Unsafe("invalid checkpoint source for the published main commit")
    repo = worktrees.main_checkout(repo)
    event = CheckpointPublication(repo, PublishedCheckpoint("main", tip), tuple(sources),
                                  os.environ["WORKTREE_PURGE_PREVIOUS"])
    if (receipt := _save_publication(_new_ends(repo, event))) is not None:
        _ = _replay_publication(receipt)


def main() -> int:
    match sys.argv[1:]:
        case []:
            _ = end_finished_worktrees(Nightly())
        case ["--published-main", checkout, tip] if _oid(tip):
            if "WORKTREE_PURGE_SOURCES" in os.environ and "WORKTREE_PURGE_PREVIOUS" in os.environ:
                _record_legacy_main(Path(checkout), tip)
            else:
                _ = end_finished_worktrees(CheckpointPublication(Path(checkout), PublishedCheckpoint("main", tip)))
        case _:
            print("usage: purge [--published-main CHECKOUT COMMIT]", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
