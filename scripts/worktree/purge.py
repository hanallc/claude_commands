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
from scripts.lib.atomic_file import (
    AtomicDurabilityUnconfirmed, TEMPORARY_NAME, create_text_atomic, prepared_replacement, sync_folder,
    write_text_atomic,
)
from scripts.lib.process_failure import failure_detail
from scripts.message import send_budget, session_records, session_send
from scripts.production import production_doc, staff, staff_sources, unit_config
from scripts.worktree import worktrees
from scripts.worktree.worktree_records import (
    PolicyUnavailable as PolicyUnavailable, PurgeMode as PurgeMode, purge_policy as purge_policy,
    FolderIdentity, GenerationLocation, WorktreeGenerationRecord, checkout_record_with_generation,
    decode_record_with_generation, prove_checkout_identity, read_record_with_generation, record_with_generation,
)
from scripts.worktree.worktree_records import MakeStage, RecordedWorktreeOutput, WorktreeRecord, proof_git_environment, state_folder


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
    common: removal_guard.Identity
    registration: Path
    checkout: _TreeProof | None
    output: _TreeProof | None
    entry: _TreeProof
    sidecars: dict[Path, build_folders.SidecarIdentity]
    assigned_output: Path
    hold: _Hold | None = None
    registration_removed: bool = False
    done: bool = False
    captures: dict[Path, Path] = field(default_factory=dict[Path, Path])
    completed: set[Path] = field(default_factory=set[Path])
    capture_names: set[Path] = field(default_factory=set[Path])


def _record_key(record: WorktreeRecord) -> str:
    return (record.generation if isinstance(record, WorktreeGenerationRecord)
            else hashlib.sha256(repr(record).encode()).hexdigest())


def _purge_folder() -> Path:
    return state_folder().parent / "purges"


_JOURNAL_LOCKED: ContextVar[bool] = ContextVar("purge_journal_locked", default=False)
_REMOTE_RETIREMENT: ContextVar[bool] = ContextVar("purge_remote_retirement", default=False)


@contextmanager
def remote_retirement() -> Generator[None]:
    """Allow a receiver to publish retirement on the staff authority."""
    token = _REMOTE_RETIREMENT.set(True)
    try:
        yield
    finally:
        _REMOTE_RETIREMENT.reset(token)


def can_publish_retirement() -> bool:
    return staff.is_owner() or _REMOTE_RETIREMENT.get()


@contextmanager
def _journal_transaction() -> Generator[None]:
    """Take the staff row and end locks before the move lock, when required."""
    if _JOURNAL_LOCKED.get():
        yield
        return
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


def _publish_evidence(path: Path, text: str) -> None:
    _require_journal_lock()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with prepared_replacement(path, text, mode=0o600) as temporary:
        with build_folder_lock.folder_parent(path, Path("/"), create=False) as parent:
            session_move.rename_exclusive(parent, temporary.name, parent, path.name)
            _sync_state_folders(path.parent)


def _recover_staging_alias(path: Path, before: os.stat_result) -> os.stat_result:
    if before.st_nlink != 2 or not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
        raise _Damaged(f"{path}: invalid journal links")
    with build_folder_lock.folder_parent(path, Path("/"), create=False) as parent:
        key = removal_guard.identity(before)
        aliases: list[str] = []
        for name in os.listdir(parent):
            match = TEMPORARY_NAME.fullmatch(name)
            if match is None or match["target"] != path.name:
                continue
            with suppress(FileNotFoundError):
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if removal_guard.identity(info) == key:
                    aliases.append(name)
        if len(aliases) != 1:
            raise _Damaged(f"{path}: unexplained journal links")
        pid = int(aliases[0].rsplit(".", 3)[-3])
        if pid <= 1:
            raise _Damaged(f"{path}: invalid staging writer")
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            pass
        else:
            raise _Damaged(f"{path}: the staging writer is still present")
        removal_guard.require_identity(parent, path.name, key)
        removal_guard.require_identity(parent, aliases[0], key)
        os.unlink(aliases[0], dir_fd=parent)
        os.fsync(parent)
        return os.stat(path.name, dir_fd=parent, follow_symlinks=False)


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
        if not stat.S_ISREG(before.st_mode) or before.st_nlink not in ((1,) if observe else (1, 2)):
            raise _Damaged(f"{path}: invalid journal file")
        try:
            state = decode(stream)
        except (ValueError, RecursionError) as error:
            raise _Damaged(f"{path}: damaged transaction. {error}") from error
        if not observe:
            try:
                if before.st_nlink == 2:
                    before = _recover_staging_alias(path, before)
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
            _publish_evidence(path, line)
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
    registration: Path | None = None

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
    version: int
    purge: _Pending | None = None
    retirement: RetirementEvidence | None = None
    successor: str = ""
    initial: CheckoutGeneration | None = None
    staff_published: bool = False


_WRITE_VERSION = 5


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
            return _Pending(_saved_identity(path, common), registered, checkout_proof,
                            tree(output), proof, sides, assigned)
        case _:
            raise _Damaged(f"{path}: invalid purge plan")


def _generation_header(path: Path, value: object) -> _Transaction:
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        match fields:
            case {"version": int(version), "record": str(key), "ticket": str(ticket), "original": str(original),
                  "branch": str(branch)} if type(version) is int and version in (3, 4, 5):
                if (re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{32}", path.stem)
                        and path.stem == f"{key}-{ticket}" and branch and "\0" not in branch):
                    checkout = _saved_path(original)
                    if version == 3:
                        registration = fields.get("registration")
                        if not isinstance(registration, str) or len(Path(registration).parents) < 3:
                            raise _Damaged("invalid saved registration path")
                        entry = _saved_path(registration)
                        owner = CheckoutGeneration(key, checkout, branch, entry.parents[2], ticket, None, entry)
                        plan = _decode_plan(path, owner, fields)
                        if plan.checkout is not None:
                            owner = replace(owner, identity=plan.checkout.identity)
                        return _Transaction(owner, version, plan)
                    repo, identity = fields.get("repo"), fields.get("identity")
                    registration = fields.get("registration")
                    if (isinstance(repo, str) and (identity is not None or version < 5)
                            and (registration is None or isinstance(registration, str))):
                        return _Transaction(CheckoutGeneration(
                            key, checkout, branch, _saved_path(repo), ticket,
                            _saved_identity(path, identity) if identity is not None else None,
                            _saved_path(registration) if registration is not None else None), version)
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
    for line in stream:
        if not line.endswith(b"\n"):
            raise _Damaged("incomplete transaction event")
        state = _transition(path, state, cast(object, json.loads(line)))
    return state


def _transition(path: Path, state: _Transaction, event: object) -> _Transaction:
    plan, evidence, owner = state.purge, state.retirement, state.generation
    if isinstance(event, list):
        items = cast(list[object], event)
        if len(items) == 2 and items[0] == "plan" and plan is None and not state.successor:
            proposed = _decode_plan(path, owner, items[1])
            if proposed.checkout is not None and owner.identity is None:
                owner = replace(owner, identity=proposed.checkout.identity)
            return replace(state, generation=owner, purge=proposed)
    event = cast(object, event)
    match event:
        case ["verified move", str(checkout), str(repo), str(branch), [int(device), int(inode)]] if (
                plan is None and branch and not state.successor):
            location = _saved_path(checkout)
            identity = _saved_identity(path, [device, inode])
            repository = _saved_path(repo)
            if (owner.original == location
                    and (owner.repo != repository or owner.identity not in (None, identity))):
                raise _Damaged("the verified move changes the bound checkout or repository")
            return replace(state, initial=state.initial or owner, generation=replace(
                owner, original=location, repo=repository, branch=branch, identity=identity,
                registration=owner.registration if owner.repo == repository else None))
        case ["retire", str(unit), str(session), str(config), str(date), str(pane_session),
              str(pane_id), str(pane_terminal)] if evidence is None and unit and session and not state.successor:
            return replace(state, retirement=RetirementEvidence(
                unit, session, config, date, pane_session, pane_id, pane_terminal))
        case ["retired", True] if (evidence is not None and not evidence.removed and plan is not None
                                  and plan.done and not state.successor):
            return replace(state, retirement=replace(evidence, removed=True, retains_branch=True))
        case "staff published" if evidence is not None and evidence.removed and not state.staff_published and not state.successor:
            return replace(state, staff_published=True)
        case ["successor", str(key)] if (not state.successor and evidence is not None and evidence.removed
                                        and (state.staff_published or state.version < 5)
                                        and key != owner.record and re.fullmatch(r"[0-9a-f]{64}", key)):
            return replace(state, successor=key)
        case ["removed", str(original)] if plan is not None:
            _complete_capture(plan, _saved_path(original))
        case [str(original), None] if plan is not None and state.version < 5:
            _complete_capture(plan, _saved_path(original))
        case ["cancel capture", str(original)] if plan is not None:
            entry = _saved_path(original)
            if plan.done or entry not in plan.captures or entry in plan.completed:
                raise _Damaged(f"{entry}: cancellation has no open intent")
            del plan.captures[entry]
        case ["capture", str(original), str(capture)] if plan is not None:
            _capture(owner, plan, _saved_path(original), _saved_path(capture))
        case [str(original), str(capture)] if plan is not None and state.version < 5:
            _capture(owner, plan, _saved_path(original), _saved_path(capture))
        case _ if plan is not None:
            return replace(state, purge=_purge_event(state, plan, event))
        case _:
            raise _Damaged("invalid transaction event")
    return state


def _capture(owner: CheckoutGeneration, plan: _Pending, entry: Path, saved: Path) -> None:
    roots = (owner.original, plan.assigned_output, plan.registration)
    allowed = (entry in plan.sidecars if plan.registration_removed else
               any(entry.is_relative_to(root) for root in roots))
    if (plan.done or not allowed or entry in plan.captures
            or saved.parent.parent != entry.parent or saved.name != entry.name or saved in plan.capture_names
            or not re.fullmatch(r"\.removal-[a-f0-9]{32}", saved.parent.name)):
        raise _Damaged(f"{entry}: invalid capture intent")
    plan.captures[entry] = saved
    plan.capture_names.add(saved)


def _complete_capture(plan: _Pending, entry: Path) -> None:
    if plan.done or entry not in plan.captures or entry in plan.completed:
        raise _Damaged(f"{entry}: removal has no open intent")
    plan.completed.add(entry)


def _append(path: Path, state: _Transaction, event: object) -> _Transaction:
    updated = _transition(path, state, event)
    if event in ("registration removed", "done"):
        _validate_targets(updated)
    _write_journal(path, event)
    return updated


def _read_transaction(path: Path, *, observe: bool = False,
                      successor_candidate: CheckoutGeneration | None = None) -> _Transaction | None:
    state = _read_journal(path, lambda stream: _decode_transaction(path, stream), observe=observe)
    if state is None:
        return None
    previous = state
    chain = [state]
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
        if target is None:
            raise _Damaged("the successor generation is missing")
        _validate_successor(previous, target.initial or target.generation)
        chain.append(target)
        previous = target
    successors: dict[Path, CheckoutGeneration] = {}
    if successor_candidate is not None and previous is state:
        _validate_successor(state, successor_candidate)
        successors[successor_candidate.original] = successor_candidate
    for link in reversed(chain):
        owner = link.generation
        _validate_targets(link, successor=successors.get(owner.original))
        _ = successors.setdefault(owner.original, owner)
    return state


def _validate_successor(state: _Transaction, target: CheckoutGeneration) -> None:
    owner, evidence = state.generation, state.retirement
    if (evidence is None or not evidence.removed
            or (target.original, target.repo, target.branch) != (owner.original, owner.repo, owner.branch)
            or target.identity is None or target.identity == owner.identity or target.record == owner.record):
        raise _Damaged("the successor does not match the retired checkout")


def _validate_targets(state: _Transaction, *, successor: CheckoutGeneration | None = None) -> None:
    plan, owner = state.purge, state.generation
    if plan is None or not plan.registration_removed:
        return
    _ = _prove_generation(state, registration_removed=True, successor=successor is not None)
    successor_key = successor.record if successor is not None else ""
    for path, proof in ((owner.original, plan.checkout), (plan.assigned_output, plan.output),
                        (plan.registration, plan.entry)):
        if not _present(path):
            continue
        actual = removal_guard.identity(path.lstat())
        if (successor is None or successor.original != owner.original
                or not _present(owner.original) or removal_guard.identity(owner.original.lstat()) != successor.identity
                or proof is not None and actual == proof.identity):
            raise _Damaged(f"{path}: a completed purge target is still present")
        if path == plan.registration and _backlink(path) != successor.original / ".git":
            raise _Damaged(f"{path}: the Git registration does not belong to the successor")
    if removal_guard.identity(plan.registration.parents[1].lstat()) != plan.common:
        raise _Damaged("the saved Git repository changed")
    if plan.done:
        current = checkout_record_with_generation(owner.original)
        if current is not None and _record_key(current) != successor_key:
            raise _Damaged("a completed purge still has a worktree record")
        if any(_present(capture) for capture in plan.captures.values()):
            raise _Damaged("a completed purge still has a captured entry")
        for path, identity in plan.sidecars.items():
            if _present(path) and (not successor_key or _sidecar_stamp(path.lstat()) == identity):
                raise _Damaged(f"{path}: a completed purge sidecar is still present")


def _purge_event(state: _Transaction, pending: _Pending, event: object) -> _Pending:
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
        case "registration removed" if not pending.registration_removed:
            roots = {pending.registration}
            if pending.output is not None:
                roots.add(pending.assigned_output)
            if pending.checkout is not None and (hold is None or not hold.moved_ctime):
                raise _Damaged(f"{state.generation.original}: the checkout move is incomplete")
            if roots - pending.completed or pending.captures.keys() - pending.completed:
                raise _Damaged("removal completion requires every target and capture")
            return replace(pending, registration_removed=True)
        case "done" if pending.registration_removed and not pending.done:
            open_captures = pending.captures.keys() - pending.completed
            if open_captures and (state.version >= 5 or open_captures - pending.sidecars.keys()):
                raise _Damaged("the purge still has open removal intents")
            return replace(pending, done=True)
        case "hold removed" if pending.registration_removed and hold is not None and hold.moved_ctime and not hold.removed:
            return replace(pending, hold=replace(hold, removed=True))
        case _:
            raise _Damaged("invalid purge event")


def _write_generation(path: Path, generation: CheckoutGeneration) -> None:
    fields = {**asdict(generation), "version": _WRITE_VERSION, "original": str(generation.original),
              "repo": str(generation.repo),
              "registration": str(generation.registration) if generation.registration is not None else None}
    _write_journal(path, fields, create=True)


def _write_pending(path: Path, state: _Transaction, pending: _Pending) -> _Transaction:
    fields = {"common": pending.common, "registration": str(pending.registration), "entry": asdict(pending.entry),
              "checkout": asdict(pending.checkout) if pending.checkout is not None else None,
              "assigned_output": str(pending.assigned_output),
              "output": asdict(pending.output) if pending.output is not None else None,
              "sidecars": {str(name): value for name, value in pending.sidecars.items()}}
    return _append(path, state, ["plan", fields])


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
    env = proof_git_environment()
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
                state = _read_transaction(file)
                if state is None:
                    raise _Damaged(f"{file}: the purge transaction disappeared")
                pending = state.purge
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


def _restore_capture(parent: int, wrapper: int, state: _Transaction) -> None:
    owner, pending = state.generation, state.purge
    assert pending is not None
    folder = owner.held_folder()
    assert pending.hold is not None and isinstance(pending.checkout, _TreeProof)
    try:
        if (removal_guard.identity(os.fstat(parent)) != pending.checkout.parent
                or not build_folder_lock.parent_current(folder.parent, parent)
                or removal_guard.mount_id(parent) != removal_guard.mount_id(wrapper)):
            raise _Unsafe("the original parent changed")
        removal_guard.require_identity(parent, folder.parent.name, pending.hold.wrapper)
        session_move.rename_exclusive(wrapper, folder.name, parent, owner.original.name)
    except (OSError, ValueError, removal_guard.Refused) as error:
        actual = folder if _present(folder) else owner.original
        raise _Unsafe(f"{actual}: cannot confirm restoration of the captured entry. {error}") from error
    raise _Unsafe(f"{owner.original}: restored the entry captured during the hold rename")


def _hold_checkout(target: removal_guard.CleanupTarget, journal: Path, state: _Transaction) -> _Transaction:
    owner, pending = state.generation, state.purge
    assert pending is not None
    checked = target.checked
    previous = pending.checkout
    assert isinstance(previous, _TreeProof)
    folder = owner.held_folder()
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
            state = _append(journal, state, ["hold", *wrapper, intent.original_ctime])
        elif pending.hold != intent:
            raise _Unsafe(f"{folder.parent}: the hold intent changed")
        removal_guard.check_cleanup(checked, target.approval)
        removal_guard.require_identity(checked.parent, name, wrapper)
        session_move.rename_exclusive(checked.parent, checked.name, descriptor, checked.name)
        moved = os.stat(checked.name, dir_fd=descriptor, follow_symlinks=False)
        removal_guard.require_identity(checked.parent, name, wrapper)
        if removal_guard.identity(moved) != previous.identity:
            _restore_capture(checked.parent, descriptor, state)
        if cleanup.entry_stamp(moved)[:-1] != cleanup.entry_stamp(checked.info)[:-1]:
            raise _Unsafe(f"{folder}: the checkout changed during the hold rename")
        return _append(journal, state, ["moved", moved.st_ctime_ns])
    finally:
        os.close(descriptor)


def _check_hold(journal: Path, state: _Transaction) -> bool:
    owner, pending = state.generation, state.purge
    assert pending is not None
    hold, previous = pending.hold, pending.checkout
    assert hold is not None and isinstance(previous, _TreeProof)
    folder = owner.held_folder()
    _canonical(folder.parent)
    bounds = cleanup.CleanupBounds(Path.home().resolve(), build_folders.build_root(), frozenset())
    _managed_mac_paths(bounds.home, (folder,))
    _clear_mounts((folder.parent,), removal_guard.platform_mount_points())
    with build_folder_lock.folder_parent(folder.parent, Path("/"), create=False) as parent:
        if not _present(folder.parent) and hold.moved_ctime and pending.registration_removed:
            os.fsync(parent)
            _ = _append(journal, state, "hold removed")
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
                    _restore_capture(parent, wrapper, state)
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
                        if _read_transaction(journal) != state:
                            raise _Damaged("the checkout hold transaction changed")
                        cleanup.require_no_process_use(folder.parent, (parent, wrapper, checked.parent))

                    if not pending.registration_removed:
                        require_idle()
                        return False
                    approval = removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.SAVED_CHECKOUT)
                    cleanup.remove_reviewed_purge_entries(checked, approval, before_delete=require_idle)
        finally:
            os.close(wrapper)
        if _read_transaction(journal) != state:
            raise _Damaged("the checkout hold transaction changed")
        removal_guard.remove_checked_entry(parent, folder.parent, wrapper_info, compare_stamp=False)
        os.fsync(parent)
    _ = _append(journal, state, "hold removed")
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
                if _check_hold(journal, state):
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


def _finish(record: WorktreeRecord, pending_path: Path, state: _Transaction, checkout: Path,
            output: Path, root: Path, claim: int | None,
            leases: list[build_folders.FolderRemovalLease],
            staged: Callable[[Path, Path], None], removed: Callable[[Path], None]) -> PurgedWorktree:
    pending = state.purge
    assert pending is not None
    paths = checkout, output, pending.registration
    if any(_present(path) for path in paths):
        raise _Unsafe("a checked path is still present")
    for parent in dict.fromkeys(path.parent for path in paths):
        with suppress(FileNotFoundError):
            sync_folder(parent)
    if not pending.registration_removed:
        raise _Damaged("the purge targets have no completion record")
    _ = _prove_generation(state, registration_removed=True)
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
            removed(path)
    if claim is not None:
        if not _remove_claim(output, root, claim, pending.sidecars[claim_file], staged=staged):
            raise _Unsafe("the output claim lock changed")
        removed(claim_file)
    saved_path = worktrees.record_file(checkout)
    saved = checkout_record_with_generation(checkout)
    if saved is not None:
        if saved != record:
            raise _Unsafe("the saved worktree record changed")
        saved_path.unlink()
    with suppress(FileNotFoundError):
        sync_folder(saved_path.parent)
    proven = _append(pending_path, state, "done")
    return _purged_result(proven)


def _recorded_removals(pending: _Pending) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    completed = dict.fromkeys(path for path in pending.captures if path in pending.completed)
    captures: list[Path] = []
    for original, capture in pending.captures.items():
        if _present(capture):
            captures.append(capture)
        elif not _present(original):
            completed[original] = None
    return tuple(completed), tuple(captures)


def _prove_removed(state: _Transaction) -> tuple[Path, Path, Path]:
    pending, owner = state.purge, state.generation
    if pending is None or not pending.done:
        raise _Unsafe("the checkout removal is not confirmed")
    _validate_targets(state)
    if (_present(worktrees.record_file(owner.original)) or _recorded_removals(pending)[1]
            or any(_present(path) for path in pending.sidecars)):
        raise _Unsafe("the checkout removal is not confirmed")
    return owner.original, pending.assigned_output, pending.registration


def _purged_result(state: _Transaction) -> PurgedWorktree:
    paths = _prove_removed(state)
    plan = state.purge
    assert plan is not None
    hold = state.generation.held_folder() if plan.hold and not plan.hold.removed else None
    return PurgedWorktree(*paths, hold)


def _pending_result(paths: tuple[Path, ...], reasons: tuple[str, ...], state: _Transaction,
                    removed: tuple[Path, ...] = ()) -> WorktreePurgePending:
    kept = tuple(path for path in paths if _present(path))
    pending = state.purge
    if pending is None:
        return WorktreePurgePending(kept, reasons, removed)
    try:
        if pending.hold is not None and _present(folder := state.generation.held_folder()):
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
    state: _Transaction | None = None
    pending: _Pending | None = None
    pending_path = _purge_folder()
    saved = checkout_record_with_generation(checkout)
    if mode is PurgeMode.REMOVE:
        _canonical(pending_path)
        key = _record_key(record)
        journal = _pending_file(key)
        if journal is None and _present(pending_path / worktrees.record_file(checkout).name):
            raise _Unsafe("an earlier purge journal requires review")
        if saved is not None:
            if (_record_key(saved) != key or (saved.path, saved.repo, saved.branch, saved.layout, saved.stage)
                    != (record.path, record.repo, record.branch, record.layout, record.stage)):
                raise _Unsafe("the saved worktree record changed")
            record = saved
        if journal is not None:
            if saved is not None:
                record, pending_path, state = _bind_record(saved)
                saved = record
            else:
                pending_path = journal
                state = _read_transaction(journal)
            if state is None:
                raise _Damaged("the checkout generation is unavailable")
            _ = _prove_generation(state, _checkout_generation(_record_key(record), checkout, repo, record.branch),
                                  registration_removed=state.purge is not None and state.purge.registration_removed)
            pending = state.purge
            if state.successor or pending is not None and pending.assigned_output != output:
                raise _Damaged("the purge transaction names a different assignment or has a successor")
    if pending is not None and pending.common != removal_guard.identity(repository.common_dir_status):
        raise _Unsafe("the saved Git repository changed")
    if pending is not None and pending.registration.parent != common / "worktrees":
        raise _Unsafe("the saved registration is outside the exact Git repository")
    if pending is not None and pending.done:
        status.append(_CommitStatus(outside_main=0))
        assert state is not None
        return _purged_result(state)

    if pending is not None and (hold := pending.hold) is not None and not hold.removed:
        assert state is not None
        folder = state.generation.held_folder()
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
        assert state is not None
        return _pending_result(paths, ("a captured entry needs review",), state)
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
        assert state is not None
        process_folders += (state.generation.held_folder().parent,)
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
            assert state is not None
            return _pending_result(paths, result.reasons, state)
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
        if staff.is_owner():
            try:
                staff_fd = stack.enter_context(build_folder_lock.hold_named_lock(
                    staff_path, Path("/"), mode=fcntl.LOCK_SH, create=True, busy=hold, changed=hold))
            except BlockingIOError as error:
                raise _InUse(str(error)) from error
            if staff_fd is not None:
                fds.append(staff_fd)
        elif not isinstance(reason, UnitRetirement) or not _REMOTE_RETIREMENT.get():
            raise _InUse("the publication requires the local staff authority")
        elif isinstance(lock := staff.worktree_write_lock_status(), staff.StaffWorktreeWriteLockHeld):
            raise _InUse(f"staff lock held: {lock.lock}")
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

    transaction = state
    armed = pending is not None

    def prove_identity() -> None:
        assert transaction is not None and pending is not None
        _ = _prove_generation(transaction, registration_removed=(
            pending.registration_removed or pending.registration in pending.captures
            and not _present(pending.registration)))

    def arm() -> None:
        nonlocal pending, transaction, armed, record, pending_path
        before_delete()
        if transaction is None:
            assert saved is not None
            record, pending_path, transaction = _bind_record(saved)
        if pending is None:
            proposed = _Pending(removal_guard.identity(repository.common_dir_status), entry,
                                proofs.get(checkout), proofs.get(output), proofs[entry], sidecars, output)
            armed = True
            transaction = _write_pending(pending_path, transaction, proposed)
            pending = transaction.purge
        assert pending is not None
        prove_identity()
        for original, capture in tuple(pending.captures.items()):
            if original in pending.completed:
                continue
            if not _present(original) and not _present(capture):
                parent = next(parent for parent in original.parents if _present(parent))
                sync_folder(parent)
                record_removed(original)
            elif not _present(capture):
                if pending.registration_removed:
                    if _sidecar_stamp(original.lstat()) != pending.sidecars[original]:
                        raise _Damaged(f"{original}: cannot cancel the saved sidecar intent")
                elif not any(original in target.approval.entries for target in targets):
                    raise _Damaged(f"{original}: cannot cancel the saved removal intent")
                transaction = _append(pending_path, transaction, ["cancel capture", str(original)])

    def record_capture(original: Path, captured: Path) -> None:
        nonlocal transaction
        assert transaction is not None
        transaction = _append(pending_path, transaction, ["capture", str(original), str(captured)])

    def record_removed(original: Path) -> None:
        nonlocal transaction
        assert transaction is not None
        transaction = _append(pending_path, transaction, ["removed", str(original)])

    try:
        if targets:
            progress = removal_guard.RemovalProgress(record_capture, record_removed)

            def approved(target: removal_guard.CleanupTarget) -> removal_guard.CleanupTarget:
                def hold() -> None:
                    nonlocal transaction
                    assert transaction is not None
                    # Output deletion can take a long time. Prove Git again just before the checkout moves.
                    prove_identity()
                    transaction = _hold_checkout(target, pending_path, transaction)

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
        assert transaction is not None
        plan = transaction.purge
        assert plan is not None
        if not plan.registration_removed:
            for parent in dict.fromkeys(path.parent for path in paths):
                with suppress(FileNotFoundError):
                    sync_folder(parent)
            transaction = _append(pending_path, transaction, "registration removed")
        return _finish(record, pending_path, transaction, checkout, output, root, claim, leases,
                       record_capture, record_removed)
    except (_InUse, OSError, ValueError, RuntimeError, KeyboardInterrupt, removal_guard.Refused,
            production_doc.ProductionPathsError, subprocess.SubprocessError) as error:
        if armed:
            removed = error.deleted if isinstance(error, removal_guard.PartialCleanup) else ()
            with suppress(OSError, ValueError):
                if (visible := _read_transaction(pending_path, observe=True)) is not None:
                    return _pending_result(paths, (str(error) or type(error).__name__,), visible, removed)
            return WorktreePurgePending(paths, (str(error) or type(error).__name__,), removed)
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
                        result = _pending_result((*paths, pending.registration), (str(error),), state)
    return replace(result, outside_main=status[-1].outside_main, on_destination=status[-1].on_destination) if status else result


@dataclass(frozen=True)
class CheckpointSource:
    checkout: Path
    branch: str
    commit: str
    unit: staff.StaffId
    generation: str = ""

    def names(self, record: WorktreeRecord) -> bool:
        """Match the checkout by its generation, so a later move keeps the publication."""
        if self.generation and isinstance(record, WorktreeGenerationRecord):
            return record.generation == self.generation
        return self.checkout == Path(record.path) and self.branch == record.branch


def checkpoint_source(checkout: Path, branch: str, commit: str, unit: staff.StaffId) -> CheckpointSource:
    """Capture the checkout generation with the published source."""
    try:
        record = checkout_record_with_generation(checkout) if purge_policy() is PurgeMode.REMOVE else None
    except (OSError, ValueError):
        record = None
    generation = record.generation if isinstance(record, WorktreeGenerationRecord) else ""
    return CheckpointSource(checkout, branch, commit, unit, generation)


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
    if _JOURNAL_LOCKED.get():
        saved = _read_journal(path, lambda stream: _decode_end(path, cast(object, json.load(stream))))
        if saved is None:
            raise FileNotFoundError(path)
        return saved
    _canonical(path)
    return _decode_end(path, cast(object, json.loads(path.read_text())))


def _decode_end(path: Path, decoded: object) -> _PendingEnd:
    record = decode_record_with_generation(path, decoded)
    if _end_file(record) != path:
        raise _Unsafe(f"{path}: the end record identity does not match")
    if isinstance(decoded, dict):
        fields = cast(dict[str, object], decoded)
        saved_at, end = fields.get("saved_at"), fields.get("end")
        if isinstance(saved_at, (int, float)) and not isinstance(saved_at, bool) and 0 < saved_at < float("inf") and isinstance(end, dict):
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
        _require_journal_lock()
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
            if (source.names(record) and _oid(source.commit)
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
    state: _Transaction
    legacy: bool = False

    @property
    def generation(self) -> CheckoutGeneration:
        return self.state.generation

    @property
    def evidence(self) -> RetirementEvidence | None:
        return self.state.retirement

    @property
    def successor(self) -> str:
        return self.state.successor


def _decode_legacy_receipt(stream: BinaryIO) -> dict[str, object]:
    decoded = cast(object, json.load(stream))
    if not isinstance(decoded, dict):
        raise _Damaged("invalid retirement receipt")
    return cast(dict[str, object], decoded)


def _read_retirement(row: staff.StaffRow, *,
                     successor_candidate: CheckoutGeneration | None = None) -> RetirementReceipt | None:
    location = row.worktree
    if isinstance(location, staff.WorktreeUnfilled):
        return None
    if key := staff.worktree_generation(location):
        path = _pending_file(key)
        state = (_read_transaction(path, successor_candidate=successor_candidate)
                 if path is not None else None)
        if path is None or state is None:
            raise _Damaged(f"{location.path}: the checkout generation is unavailable")
        if isinstance(location, staff.PresentWorktree) and _present(location.path):
            saved = checkout_record_with_generation(location.path)
            if saved is None or _record_key(saved) != key:
                raise _Damaged(f"{location.path}: the checkout generation has no matching record")
            _, _, state = _bind_record(saved, state=state)
        if state.generation.original != location.path:
            raise _Damaged(f"{location.path}: the checkout generation names another location")
        evidence = state.retirement
        if isinstance(location, staff.RemovedWorktree) and isinstance(location.branch, staff.ParkedBranch):
            if state.generation.branch != location.branch.value:
                raise _Damaged(f"{path}: the recorded retirement branch changed")
        if evidence is not None and (evidence.unit != row.id or evidence.session != row.current_session):
            raise _Damaged(f"{path}: the retirement belongs to another unit or session")
        if isinstance(location, staff.RemovedWorktree) and (evidence is None or not evidence.removed):
            raise _Damaged(f"{path}: the checkout generation has no completed retirement")
        return RetirementReceipt(path, state)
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
            return RetirementReceipt(path, _Transaction(owner, 0, retirement=evidence), legacy=True)
        case _:
            raise _Unsafe(f"{path}: unreadable or contradictory retirement receipt")


def read_durable_retirement(row: staff.StaffRow) -> RetirementReceipt | None:
    with _journal_transaction():
        return _read_retirement(row)


def read_recovery_retirement(row: staff.StaffRow) -> RetirementReceipt | None:
    with _journal_transaction():
        candidate = None
        if (isinstance(location := row.worktree, staff.RemovedWorktree)
                and staff.worktree_generation(location) and _present(location.path)):
            record = checkout_record_with_generation(location.path)
            if not isinstance(record, WorktreeGenerationRecord):
                raise _Damaged("the recovery checkout has no generation")
            candidate = _checkout_generation(record.generation, location.path, Path(record.repo), record.branch)
            if record.checkout_identity != candidate.identity:
                raise _Damaged("the recovery checkout identity changed")
        return _read_retirement(row, successor_candidate=candidate)


def _checkout_generation(key: str, path: Path, repo: Path, branch: str) -> CheckoutGeneration:
    try:
        info = path.lstat()
    except FileNotFoundError:
        identity = None
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise _Damaged(f"{path}: the checkout is not a real directory")
        identity = removal_guard.identity(info)
    return CheckoutGeneration(key, path, branch, repo, key[:32], identity)


def _generation_path(owner: CheckoutGeneration) -> Path:
    return _pending_file(owner.record) or _purge_folder() / f"{owner.record}-{owner.ticket}.json"


def _generation_location(owner: CheckoutGeneration) -> GenerationLocation:
    return GenerationLocation(owner.original, owner.repo,
                              FolderIdentity(*owner.identity) if owner.identity is not None else None,
                              owner.registration)


def _prove_generation(state: _Transaction, current: CheckoutGeneration | None = None, *,
                      registration_removed: bool = False, successor: bool = False) -> Path | None:
    owner, plan = state.generation, state.purge
    target = current if current is not None else owner
    if target.record != owner.record or (plan is not None and
            (target.original, target.repo, target.branch) != (owner.original, owner.repo, owner.branch)):
        raise _Damaged("the checkout does not match the saved generation")
    if target.identity is None and plan is not None:
        target = replace(target, identity=owner.identity)
    if plan is not None:
        if owner.registration not in (None, plan.registration):
            raise _Damaged("the plan names another checkout registration")
        target = replace(target, registration=plan.registration)
        if plan.registration in plan.captures and not _present(plan.registration):
            registration_removed = True
    return prove_checkout_identity(owner.record, _generation_location(state.initial or owner),
                                   _generation_location(target), branch=target.branch,
                                   held=owner.held_folder() if plan is not None and plan.hold is not None else None,
                                   registration_removed=registration_removed, successor=successor)


def _bind_record(record: WorktreeRecord, *, state: _Transaction | None = None) -> tuple[
        WorktreeGenerationRecord, Path, _Transaction]:
    _require_journal_lock()
    checkout, repo, key = Path(record.path), Path(record.repo), _record_key(record)
    current = _checkout_generation(key, checkout, repo, record.branch)
    path = _generation_path(current)
    if state is None:
        state = _read_transaction(path)
    if state is not None and state.successor:
        raise _Damaged("the checkout has a successor")
    if checkout_record_with_generation(checkout) != record:
        raise _Damaged(f"{checkout}: the worktree record changed")
    if state is None and current.identity is None:
        raise _Damaged(f"{checkout}: the first generation binding requires the live checkout")
    if state is not None:
        if current.identity is None and state.purge is None:
            raise _Damaged(f"{checkout}: the checkout generation is absent")
        registration = _prove_generation(state, current,
            registration_removed=state.purge is not None and state.purge.registration_removed)
    else:
        location = _generation_location(current)
        registration = prove_checkout_identity(key, location, location, branch=current.branch)
    current = replace(current, registration=registration)
    if not isinstance(record, WorktreeGenerationRecord):
        if (state is None and (_present(_end_file(record)) or current.identity is None)
                and (not isinstance(record.layout, RecordedWorktreeOutput)
                     or worktrees.assigned_output_identity(checkout, record.layout.output) is None
                     or current.identity is None)):
            raise _Damaged(f"{checkout}: cannot prove adoption of the checkout generation")
        record = record_with_generation(record, key, state.generation.identity if state is not None else current.identity)
        worktrees.write_record(record)
    if current.identity is not None and record.checkout_identity not in (None, current.identity):
        raise _Damaged(f"{checkout}: the checkout identity differs from the record")
    if record.checkout_identity is None and current.identity is not None and (
            state is None or state.generation.identity == current.identity):
        record = replace(record, checkout_identity=current.identity)
        worktrees.write_record(record)
    if state is None:
        _sync_evidence(worktrees.record_file(checkout))
        _write_generation(path, current)
        state = _Transaction(current, _WRITE_VERSION)
    elif (state.generation.original, state.generation.repo, state.generation.branch, state.generation.identity) != (
            current.original, current.repo, current.branch, current.identity) and current.identity is not None:
        if state.purge is not None or record.checkout_identity != current.identity:
            raise _Damaged(f"{checkout}: cannot prove the generation move")
        _sync_evidence(worktrees.record_file(checkout))
        state = _append(path, state, ["verified move", str(checkout), str(repo), record.branch, current.identity])
    else:
        _sync_evidence(worktrees.record_file(checkout))
    return record, path, state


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
        key = staff.worktree_generation(location)
        if record is None:
            key = key or (_record_key(saved_end) if saved_end is not None else "")
            path = _pending_file(key) if key else None
            state = _read_transaction(path) if path is not None else None
            if path is None or state is None or state.purge is None or _present(location.path):
                raise _Damaged(f"{location.path}: the saved retirement generation is unavailable")
            _ = _prove_generation(state, _checkout_generation(key, location.path, repo, branch),
                                  registration_removed=state.purge.registration_removed)
        else:
            if (Path(record.repo) != repo or record.branch != branch
                    or key and (_record_key(record) != key or _pending_file(key) is None)):
                raise _Unsafe(f"{location.path}: the saved worktree record changed")
            if saved_end is not None and _record_key(record) != _record_key(saved_end):
                raise _Unsafe(f"{location.path}: the end record names another generation")
            record, path, state = _bind_record(record)
            key = record.generation
        if state.successor:
            raise _Unsafe(f"{path}: the checkout has a successor")
        _save_retirement_start(path, state, evidence)
        _ = _prove_generation(state, registration_removed=state.purge is not None and state.purge.registration_removed)
        return staff.set_worktree_with_generation(row.id, staff.worktree_with_generation(location, key),
                                                  expected=location, expected_session=row.current_session)


def _save_retirement_start(path: Path, state: _Transaction, evidence: RetirementEvidence) -> None:
    if not evidence.unit or not evidence.session:
        raise _Unsafe(f"{path}: retirement requires a unit and session")
    saved = state.retirement
    if saved is None:
        _ = _append(path, state, ["retire", evidence.unit, evidence.session, evidence.config, evidence.date,
                                  evidence.pane_session, evidence.pane_id, evidence.pane_terminal])
    elif (saved.unit, saved.session) != (evidence.unit, evidence.session):
        raise _Unsafe(f"{path}: retirement belongs to another unit or session")


def restore_successor(row: staff.StaffRow, record: WorktreeRecord, restore_config: Callable[[], None]) -> staff.StaffRow:
    """Restore the staff row while the checkout generation stays locked."""
    with staff.row_operation(str(row.id)), _journal_transaction():
        key = record_successor(row, record)
        restore_config()
        checkout = Path(record.path)
        current = checkout_record_with_generation(checkout)
        journal = _pending_file(key)
        state = _read_transaction(journal) if journal is not None else None
        if current is None or _record_key(current) != key or state is None:
            raise _Damaged(f"{checkout}: the successor generation is unavailable")
        _ = _prove_generation(state)
        location = staff.worktree_with_generation(staff.PresentWorktree(remote.local_machine(), checkout), key)
        return staff.restore_unit_with_generation(row.id, location)


def record_successor(row: staff.StaffRow, record: WorktreeRecord) -> str:
    path = Path(record.path)
    with staff.row_operation(str(row.id)), _journal_transaction():
        current = staff.authority_snapshot().by_id(row.id)
        if (current is None or current.current_session != row.current_session or current.worktree != row.worktree
                or isinstance(location := current.worktree, staff.WorktreeUnfilled)
                or isinstance(row.worktree, staff.WorktreeUnfilled)
                or staff.worktree_generation(location) != staff.worktree_generation(row.worktree)):
            raise _Damaged("the staff worktree changed before recovery")
        if checkout_record_with_generation(path) != record:
            raise _Unsafe(f"{path}: the successor worktree record changed")
        previous = staff.worktree_generation(location)
        key = record.generation if isinstance(record, WorktreeGenerationRecord) else secrets.token_hex(32)
        owner = _checkout_generation(key, path, Path(record.repo), record.branch)
        if isinstance(location, staff.PresentWorktree) and previous == key:
            _, _, target = _bind_record(record)
            if target.retirement is not None or target.successor:
                raise _Damaged("the current generation is retired")
            return key
        predecessor = _read_retirement(row, successor_candidate=owner if previous else None)
        if predecessor is not None and not predecessor.legacy:
            if predecessor.successor and predecessor.successor != key:
                raise _Damaged("the checkout generation already names another successor")
            _validate_successor(predecessor.state, owner)
            if not isinstance(location, staff.RemovedWorktree):
                raise _Damaged("recovery requires the retired staff worktree")
            _ = staff.set_worktree_with_generation(row.id, location, expected=location,
                                                   expected_session=row.current_session)
        if not isinstance(record, WorktreeGenerationRecord):
            location_proof = _generation_location(owner)
            _ = prove_checkout_identity(key, location_proof, location_proof, branch=owner.branch)
            record = record_with_generation(record, key, owner.identity)
            worktrees.write_record(record)
        _, _, target = _bind_record(record)
        if predecessor is not None and not predecessor.legacy and not predecessor.successor:
            proven = predecessor.state
            if not proven.staff_published:
                proven = _append(predecessor.path, proven, "staff published")
            _ = _append(predecessor.path, proven, ["successor", target.generation.record])
    return key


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
                    or (plan := receipt.state.purge) is None):
                raise _Damaged("the retirement generation is unavailable")
            _ = _prove_removed(receipt.state)
            if record is not None and (not isinstance(record.layout, RecordedWorktreeOutput)
                                       or record.layout.output != plan.assigned_output or _record_key(record) != key):
                raise _Unsafe("the retirement and end record name different assignments")
            if already_removed and not evidence.removed:
                raise _Unsafe("the retirement completion is pending")
            if not evidence.removed:
                receipt = replace(receipt, state=_append(receipt.path, receipt.state, ["retired", True]))
            removed = staff.worktree_with_generation(
                staff.RemovedWorktree(location.machine, location.path, staff.ParkedBranch(branch)), key)
        _ = staff.set_worktree_with_generation(row.id, removed, expected=location,
                                               expected_session=row.current_session)
        if receipt is not None and not receipt.legacy and not receipt.state.staff_published:
            receipt = replace(receipt, state=_append(receipt.path, receipt.state, "staff published"))
        if remote_completion and not key:
            _consume_evidence(retirement_journal(row))
        return receipt


def _cleanup_stamp(stream: BinaryIO) -> list[int | str]:
    info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino, hashlib.sha256(stream.read()).hexdigest()]


@dataclass(frozen=True)
class _CleanupIntent:
    file: list[int | str]
    generations: tuple[str, ...]
    receipt: str = ""


def _decode_cleanup(stream: BinaryIO) -> _CleanupIntent:
    value = cast(object, json.load(stream))
    if isinstance(value, list) and len(parts := cast(list[object], value)) in (2, 3):
        stamp, keys = parts[:2]
        receipt = parts[2] if len(parts) == 3 else ""
        match stamp:
            case [int(device), int(inode), str(digest)] if (
                    type(device) is int and type(inode) is int and min(device, inode) >= 0
                    and re.fullmatch(r"[a-f0-9]{64}", digest) and isinstance(keys, list)):
                generations: list[str] = []
                for key in cast(list[object], keys):
                    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
                        raise _Damaged("invalid cleanup generation")
                    generations.append(key)
                if isinstance(receipt, str) and tuple(generations) == tuple(sorted(set(generations))):
                    return _CleanupIntent([device, inode, digest], tuple(generations), receipt)
            case _:
                pass
    raise _Damaged("invalid evidence cleanup intent")


def _consume_evidence(path: Path, *, retry_only: bool = False, generations: tuple[str, ...] = ()) -> None:
    _require_journal_lock()
    intent_path = path.with_suffix(".json.cleanup")
    intent = _read_journal(intent_path, _decode_cleanup)
    start = intent is None
    if intent is None:
        if retry_only:
            return
        stamp = _read_journal(path, _cleanup_stamp)
        if stamp is None:
            if path.parent.is_dir():
                _sync_state_folders(path.parent)
            return
        data = (_read_journal(path, lambda stream: stream.read().decode())
                if path.parent == _publication_folder() else "")
        if data is None:
            raise _Damaged(f"{path}: the receipt disappeared before cleanup")
        intent = _CleanupIntent(stamp, generations, data)
    if path.parent == _end_folder():
        journal = _pending_file(path.stem)
        state = _read_transaction(journal) if journal is not None else None
        if (state is None or state.purge is None or not state.purge.done
                or state.retirement is not None and not state.staff_published or intent.generations or intent.receipt):
            raise _Damaged(f"{path}: the end record has no completed generation")
    elif path.parent == _publication_folder():
        if not intent.generations:
            raise _Damaged(f"{path}: the receipt cleanup has no generations")
        rows = _publication_rows(path)
        if intent.receipt:
            data = intent.receipt.encode()
            if hashlib.sha256(data).hexdigest() != intent.file[2]:
                raise _Damaged(f"{path}: the saved receipt differs from the cleanup stamp")
            saved = _decode_publication_rows(path, data)
            if rows is not None and rows != saved:
                raise _Damaged(f"{path}: the receipt changed after cleanup started")
            rows = saved
        if rows is None or _publication_generations(rows) != intent.generations:
            raise _Damaged(f"{path}: the receipt cleanup generations changed")
        for key, _, destination, tip, unit, source in sorted(rows):
            _publication_covered(_end_folder() / f"{key}.json", PublishedCheckpoint(destination, tip, unit, source))
    elif intent.generations or intent.receipt:
        raise _Damaged(f"{path}: the legacy receipt has unexpected generations")
    if start:
        fields = [intent.file, intent.generations, intent.receipt] if intent.receipt else [intent.file, intent.generations]
        _publish_evidence(intent_path, json.dumps(fields) + "\n")
    actual = _read_journal(path, _cleanup_stamp)
    if actual is not None:
        if actual != intent.file:
            raise _Damaged(f"{path}: the evidence changed after cleanup started")
        path.unlink()
    try:
        _sync_state_folders(path.parent)
    except OSError as error:
        raise _durability_unknown(path, error) from error
    intent_path.unlink()
    _sync_state_folders(intent_path.parent)


def _retry_evidence_cleanup() -> None:
    for folder in (_end_folder(), _publication_folder()):
        for intent in sorted(folder.glob("*.json.cleanup")):
            path = intent.with_suffix("")
            try:
                with ExitStack() as stack:
                    if folder == _end_folder():
                        stack.enter_context(_end_lock(path))
                    stack.enter_context(_journal_transaction())
                    _consume_evidence(path, retry_only=True)
            except (OSError, ValueError, worktrees.Refused) as error:
                _end_report(path, "", None, f"Evidence cleanup pending. {error}")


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
    with staff.row_operation(str(row.id)), _end_lock(path), _journal_transaction():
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
        _consume_evidence(path)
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
    if not can_publish_retirement():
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
        if record != saved.record:
            saved = replace(saved, record=record)
            _write_end(path, saved)
        return saved
    if isinstance(reason, PublishedCheckpoint):
        if isinstance(saved.reason, UnitRetirement) or not _applicable_end(saved.reason, reason, record):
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


def _decode_publication_rows(receipt: Path, data: bytes) -> set[_PublicationRow]:
    decoded = cast(object, json.loads(data))
    if (receipt.stem.rsplit("-", 1)[-1] != hashlib.sha256(data).hexdigest()
            or not isinstance(decoded, list) or not decoded):
        raise _Damaged(f"{receipt}: invalid publication receipt")
    rows: set[_PublicationRow] = set()
    values = cast(list[object], decoded)
    for row in values:
        match row:
            case [str(key), str(checkout), str(destination), str(tip), str(unit), str(source)] if (
                    re.fullmatch(r"[a-f0-9]{64}", key) and _oid(tip) and _oid(source)
                    and destination and "\0" not in destination):
                _ = _saved_path(checkout)
                rows.add((key, checkout, destination, tip, unit, source))
            case _:
                raise _Damaged(f"{receipt}: invalid publication source")
    if len(rows) != len(values):
        raise _Damaged(f"{receipt}: duplicate publication source")
    return rows


def _publication_rows(receipt: Path) -> set[_PublicationRow] | None:
    return _read_journal(receipt, lambda stream: _decode_publication_rows(receipt, stream.read()))


def _save_publication(candidates: dict[Path, _PendingEnd]) -> Path | None:
    with _journal_transaction():
        rows: set[_PublicationRow] = set()
        for candidate in candidates.values():
            reason, record = candidate.reason, candidate.record
            assert isinstance(reason, PublishedCheckpoint)
            try:
                current = _find_generation(_record_key(record), Path(record.path))
                if current is None:
                    raise _Damaged("the publication no longer names the same generation")
                if current.path != record.path and isinstance(record, WorktreeGenerationRecord):
                    owner = replace(_checkout_generation(record.generation, Path(record.path), Path(record.repo),
                                                         record.branch), identity=record.checkout_identity)
                    target = _checkout_generation(record.generation, Path(current.path), Path(current.repo), current.branch)
                    _ = prove_checkout_identity(record.generation, _generation_location(owner),
                                                _generation_location(target), branch=current.branch)
                current, _, state = _bind_record(current)
                if state.purge is not None or not _contains(Path(current.repo), f"refs/heads/{current.branch}", reason.source):
                    raise _Damaged("the live generation does not contain the published source")
                rows.add((current.generation, current.path, reason.destination, reason.tip, reason.unit, reason.source))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                _end_report(Path(record.path), record.branch, None, f"Publication pending. {error}")
        if not rows:
            return None
        tip = next(iter(rows))[3]
        data = json.dumps(sorted(rows)) + "\n"
        receipt = _publication_folder() / f"{tip}-{hashlib.sha256(data.encode()).hexdigest()}.json"
        _consume_evidence(receipt, retry_only=True)
        saved = _publication_rows(receipt)
        if saved is None:
            _publish_evidence(receipt, data)
        elif saved != rows:
            raise _Damaged(f"{receipt}: the publication differs from the source rows")
        return receipt


@contextmanager
def _end_lock(path: Path) -> Generator[None]:
    _canonical(path.parent)
    busy = BlockingIOError("another end check is in progress")
    with build_folder_lock.hold_named_lock(
            path.with_suffix(".lock"), Path("/"), mode=fcntl.LOCK_EX, create=True, busy=busy, changed=busy):
        yield


def _find_generation(key: str, checkout: Path) -> WorktreeRecord | None:
    current = checkout_record_with_generation(checkout)
    if current is not None and _record_key(current) == key:
        return current
    found: WorktreeRecord | None = None
    for path in state_folder().glob("*.json"):
        try:
            record = read_record_with_generation(path)
        except (OSError, ValueError):
            continue
        if path == worktrees.record_file(Path(record.path)) and _record_key(record) == key:
            if found is not None:
                raise _Damaged(f"{key}: more than one worktree record names the generation")
            found = record
    return found


def _transfer_publication(path: Path, checkout: Path, reason: PublishedCheckpoint, saved_at: float) -> None:
    key = path.stem
    journal = _pending_file(key)
    state = _read_transaction(journal) if journal is not None else None
    if state is not None and state.purge is not None and state.purge.done:
        if not state.successor:
            _ = _prove_removed(state)
        return
    record = _find_generation(key, checkout)
    if record is None:
        _publication_covered(path, reason)
        return
    if isinstance(record, WorktreeGenerationRecord) and state is None:
        raise _Damaged("the publication generation is unavailable")
    record, _, _ = _bind_record(record, state=state)
    _ = _save_end(path, _PendingEnd(record, reason, saved_at))
    _publication_covered(path, reason)


def _publication_covered(path: Path, reason: PublishedCheckpoint) -> None:
    journal = _pending_file(path.stem)
    state = _read_transaction(journal) if journal is not None else None
    if state is None:
        raise _Damaged("the publication generation is unavailable")
    if state.purge is not None and state.purge.done:
        return
    saved = _read_end(path)
    owner = state.generation
    if ((_record_key(saved.record), saved.record.path, saved.record.repo, saved.record.branch)
            != (owner.record, str(owner.original), str(owner.repo), owner.branch)):
        raise _Damaged("the end record names another checkout generation")
    _ = _prove_generation(state, registration_removed=state.purge is not None and state.purge.registration_removed)
    if (isinstance(saved.reason, PublishedCheckpoint) and saved.reason.source == reason.source
            and saved.reason.destination in (reason.destination, "main")
            and _contains(owner.repo, saved.reason.tip, reason.source)):
        return
    raise _Damaged("the end record is incomparable with this publication")


def _publication_generations(rows: set[_PublicationRow]) -> tuple[str, ...]:
    return tuple(sorted({key for key, *_ in rows}))


def _replay_publication(receipt: Path) -> None:
    try:
        with _journal_transaction():
            _consume_evidence(receipt, retry_only=True)
            rows = _publication_rows(receipt)
            if rows is None:
                return
            info = receipt.lstat()
            stamp = cleanup.entry_stamp(info)
            saved_at = info.st_mtime
        complete = True
        for key, checkout, destination, tip, unit, source in sorted(rows):
            path = _end_folder() / f"{key}.json"
            reason = PublishedCheckpoint(destination, tip, unit, source)
            try:
                with _end_lock(path), _journal_transaction():
                    if cleanup.entry_stamp(receipt.lstat()) != stamp:
                        raise _Damaged("the publication changed before transfer")
                    _consume_evidence(path, retry_only=True)
                    _transfer_publication(path, Path(checkout), reason, saved_at)
            except (OSError, ValueError, worktrees.Refused, subprocess.SubprocessError) as error:
                complete = False
                _end_report(Path(checkout), "", None, f"Publication pending. {error}")
        if complete:
            with _journal_transaction():
                if cleanup.entry_stamp(receipt.lstat()) == stamp:
                    _consume_evidence(receipt, generations=_publication_generations(rows))
    except (OSError, ValueError, worktrees.Refused) as error:
        _end_report(receipt, "", None, f"Kept the publication receipt. {error}")


def _end_one(path: Path, candidate: _PendingEnd, event: EndEvent, mode: PurgeMode,
             unused_days: int, main_tips: dict[Path, str]) -> PurgeResult:
    record = candidate.record
    checkout = Path(record.path)
    defer = (isinstance(event, CheckpointPublication) and event.reason.destination != "main")
    effective_mode = PurgeMode.REPORT if defer else mode
    result: PurgeResult
    with ExitStack() as stack:
        pending = candidate
        reason = pending.reason
        retry = not isinstance(event, Retirement) and isinstance(reason, UnitRetirement)
        owner = (_retry_retirement(record, reason)
                 if isinstance(reason, UnitRetirement) and (retry or effective_mode is PurgeMode.REMOVE) else None)
        if effective_mode is PurgeMode.REMOVE:
            if owner is not None:
                stack.enter_context(staff.row_operation(str(owner.id)))
            stack.enter_context(_end_lock(path))
            stack.enter_context(_journal_transaction())
            _consume_evidence(path, retry_only=True)
            if not isinstance(event, Retirement):
                pending = _read_end(path)
                if pending.reason != reason:
                    raise _Damaged("the end reason changed before the transaction")
            current = _find_generation(path.stem, Path(pending.record.path))
            if current is not None:
                if (not isinstance(event, Retirement) and isinstance(pending.record, WorktreeGenerationRecord)
                        and _pending_file(path.stem) is None):
                    raise _Damaged("the end record generation is unavailable")
                current, _, _ = _bind_record(current)
                pending = replace(pending, record=current)
            if isinstance(event, Retirement):
                pending = _save_end(path, pending)
            record = pending.record
            checkout = Path(record.path)
        if retry and owner is None:
            result = WorktreeInUse((checkout,), ("the unit retirement is no longer confirmed",))
        else:
            try:
                if (effective_mode is PurgeMode.REMOVE and owner is not None
                        and not isinstance(owner.worktree, staff.WorktreeUnfilled)
                        and owner.worktree.path == checkout):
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
            _consume_evidence(path)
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
        if mode is PurgeMode.REMOVE and isinstance(event, CheckpointPublication) and repo is not None:
            with _journal_transaction():
                new = _new_ends(repo, event)
                receipt = _save_publication(new)
            if receipt is not None:
                _replay_publication(receipt)
        else:
            new = _new_ends(repo, event) if repo is not None and not isinstance(event, Nightly) else {}
        if mode is PurgeMode.REMOVE:
            if isinstance(event, Nightly):
                _retry_evidence_cleanup()
                for receipt in sorted(_publication_folder().glob("*.json")):
                    _replay_publication(receipt)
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
            case [str(checkout), str(branch), str(commit), str(unit), str(generation)] if _oid(commit):
                sources.append(CheckpointSource(Path(checkout), branch, commit, staff.StaffId(unit), generation))
            case _:
                raise _Unsafe("invalid checkpoint source for the published main commit")
    repo = worktrees.main_checkout(repo)
    event = CheckpointPublication(repo, PublishedCheckpoint("main", tip), tuple(sources),
                                  os.environ["WORKTREE_PURGE_PREVIOUS"])
    with _journal_transaction():
        receipt = _save_publication(_new_ends(repo, event))
    if receipt is not None:
        _replay_publication(receipt)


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
