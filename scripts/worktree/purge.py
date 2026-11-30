"""Remove one finished worktree and its assigned build output."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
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
from typing import cast

from scripts.agents import remote
from scripts.disks import cleanup_old_folders as cleanup
from scripts.lib import build_folder_lock, build_folders, conf, git_files, main_sync, removal_guard, scratch
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, create_text_atomic, sync_folder, write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.message import send_budget, session_records, session_send
from scripts.production import production_doc, staff, staff_sources, unit_config
from scripts.worktree import worktrees
from scripts.worktree.worktree_records import MakeStage, RecordedWorktreeOutput, WorktreeRecord, read_record, state_folder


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


class PurgeMode(Enum):
    REPORT = "report"
    REMOVE = "remove"


@dataclass(frozen=True, kw_only=True)
class _CommitStatus:
    outside_main: int | None = field(default=None, compare=False)
    on_destination: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class PurgedWorktree(_CommitStatus):
    checkout: Path
    output: Path
    registration: Path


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
class _AbsentTree:
    """The path was absent when the removal was approved."""


type _TreeState = _TreeProof | _AbsentTree


@dataclass(frozen=True)
class _Pending:
    record: str
    common: removal_guard.Identity
    registration: Path
    checkout: _TreeState
    output: _TreeState
    entry: _TreeProof
    sidecars: dict[Path, build_folders.SidecarIdentity]
    ticket: str
    done: bool = False


def _record_key(record: WorktreeRecord) -> str:
    return hashlib.sha256(repr(record).encode()).hexdigest()


def _pending_file(path: Path) -> Path:
    return state_folder().parent / "purges" / worktrees.record_file(path).name


def _read_pending(path: Path) -> _Pending | None:
    try:
        if path.is_symlink():
            raise _Unsafe(f"{path}: the pending record is a link")
        data = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return None

    def identity(value: object) -> removal_guard.Identity:
        match value:
            case [int(device), int(inode)] if type(device) is int and type(inode) is int and min(device, inode) >= 0:
                return device, inode
            case _:
                raise _Unsafe(f"{path}: invalid saved directory identity")

    def tree(value: object) -> _TreeState:
        if value == {}:
            return _AbsentTree()
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            fingerprint = fields.get("fingerprint")
            if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return _TreeProof(identity(fields.get("parent")), identity(fields.get("identity")), fingerprint)
        raise _Unsafe(f"{path}: invalid saved tree proof")

    if isinstance(data, dict):
        fields = cast(dict[str, object], data)
        match fields:
            case {"version": 2, "record": str(key), "common": common, "registration": str(registration),
                  "checkout": checkout, "output": output, "entry": entry, "sidecars": sidecars,
                  "ticket": str(ticket), "done": bool(done)}:
                if (isinstance(sidecars, dict) and isinstance(proof := tree(entry), _TreeProof)
                        and re.fullmatch(r"[0-9a-f]{32}", ticket)):
                    sides: dict[Path, build_folders.SidecarIdentity] = {}
                    for name, value in cast(dict[str, object], sidecars).items():
                        match value:
                            case [int(device), int(inode), int(stamp)]:
                                sides[Path(name)] = device, inode, stamp
                            case _:
                                raise _Unsafe(f"{path}: invalid saved sidecar identity")
                    return _Pending(key, identity(common), Path(registration), tree(checkout), tree(output),
                                    proof, sides, ticket, done)
            case _:
                pass
    raise _Unsafe(f"{path}: invalid pending purge record")


def _write_pending(path: Path, pending: _Pending) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _canonical(path.parent)
    fields = {**asdict(pending), "version": 2, "registration": str(pending.registration),
              "sidecars": {str(name): value for name, value in pending.sidecars.items()}}
    write_text_atomic(path, json.dumps(fields) + "\n", new_file_mode=0o600)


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


def _origin_tips(repo: Path, reason: EndReason) -> dict[str, str]:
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


def _saved_unit_config(path: Path, reason: EndReason, owner: staff.StaffRow | None) -> bool:
    if (not isinstance(reason, UnitRetirement) or owner is None
            or not isinstance(owner.worktree, staff.PresentWorktree) or owner.worktree.path != path):
        return False
    parked = unit_config.parked_path(owner.id)
    try:
        for file in (path / ".unit.toml", parked):
            _canonical(file)
            if not stat.S_ISREG(file.lstat().st_mode):
                return False
        if not _git(path, "check-ignore", "--", ".unit.toml", accepted=(0, 1)).strip():
            return False
        live, saved = unit_config.read(path, cleanup=False), unit_config.read_parked(owner.id, cleanup=False)
    except (OSError, ValueError):
        return False
    return (isinstance(live, unit_config.UnitConfig) and isinstance(saved, unit_config.UnitConfig)
            and isinstance(saved.retired, unit_config.RetiredSession)
            and replace(live, retired=saved.retired, formatting=saved.formatting) == saved
            and (isinstance(live.retired, unit_config.NoRetiredSession) or live.retired == saved.retired)
            and (isinstance(live.formatting, unit_config.DefaultTaploConfig) or live.formatting == saved.formatting))


def _git_changes(checkout: git_files.Checkout, repo: Path, branch: str, findings: _Findings, *,
                 reason: EndReason, owner: staff.StaffRow | None) -> None:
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
        if name and name != "target" and (name != ".unit.toml" or not _saved_unit_config(path, reason, owner)):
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
                 status: list[_CommitStatus], worktree_commits: tuple[str, frozenset[str]]) -> str:
    head = _git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}").strip()
    if not _oid(head) or _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise _Unsafe("cannot verify complete Git history")
    tips = _origin_tips(repo, reason)
    main = tips["refs/heads/main"]
    orig_head, reflog = worktree_commits
    if orig_head and _git(repo, "cat-file", "-t", orig_head).strip() != "commit":
        raise _Unsafe(f"ORIG_HEAD does not name a commit: {orig_head}")
    revisions = "\n".join(sorted(reflog | {orig_head} if orig_head else reflog))
    commits = _git(repo, "rev-list", head, f"^{main}", "--stdin", input_text=revisions).splitlines()
    status.append(_CommitStatus(outside_main=len(commits)))
    findings.review.extend(f"commit not on origin/main: {commit}" for commit in commits)
    if orig_head in commits:
        findings.review.append(f"ORIG_HEAD: {orig_head} is absent from origin/main")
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
        if destination != main:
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
              registration: bool = False) -> tuple[removal_guard.CleanupTarget, cleanup.CleanupTree, _TreeProof]:
    checked = stack.enter_context(guard.check_registration(checkout)
                                  if registration and checkout is not None else guard.check(path))
    entries: dict[Path, cleanup.CleanupEntry] = {}
    tree = cleanup.inspect_cleanup_tree(checked, entries)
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
    pending_folder = _pending_file(root).parent
    removed: list[Path] = []
    for folder, _children, names in os.walk(claims, followlinks=False):
        for name in sorted(names):
            if not name.endswith(".lock") or name.removesuffix(".lock") in ("", ".", "..", ".nested-claims"):
                continue
            file = Path(folder) / name
            path = root / file.relative_to(claims).with_name(name.removesuffix(".lock"))
            with suppress(OSError, ValueError):
                expected = _sidecar_stamp(file.lstat())
                if _present(path):
                    continue
                _canonical(path)
                with build_folders.build_folder_claim_lock(path, root, exclusive=True, create=False) as held:
                    if held is None or any(
                            pending is not None and not pending.done and file in pending.sidecars
                            for pending in map(_read_pending, pending_folder.glob("*.json"))):
                        continue
                    if _remove_claim(path, root, held, expected=expected):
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
    saved = worktrees.checkout_record(checkout)
    if saved is not None:
        if saved != record:
            raise _Unsafe("the saved worktree record changed")
        saved_path.unlink()
        sync_folder(saved_path.parent)
    if not pending.done:
        _write_pending(pending_path, replace(pending, done=True))
    _progress_file(pending_path, pending).unlink(missing_ok=True)
    return PurgedWorktree(*paths)


def _progress_file(path: Path, pending: _Pending) -> Path:
    return path.with_name(f"{path.stem}-{pending.ticket}.progress")


def _journal_removal(path: Path, pending: _Pending, original: Path, staged: Path | None) -> None:
    line = json.dumps([str(original), str(staged) if staged is not None else None]) + "\n"
    journal = _progress_file(path, pending)
    descriptor = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as file:
        _ = file.write(line)
        file.flush()
        os.fsync(file.fileno())
    sync_folder(journal.parent)


def _recorded_removals(journal: Path, paths: tuple[Path, ...],
                       sidecars: dict[Path, build_folders.SidecarIdentity]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    completed: dict[Path, None] = {}
    staged: dict[Path, Path] = {}
    try:
        _canonical(journal)
        lines = journal.read_text().splitlines(keepends=True)
    except FileNotFoundError:
        return (), ()
    for line in lines:
        if not line.endswith("\n"):
            break
        decoded = cast(object, json.loads(line))
        if not isinstance(decoded, list):
            raise _Unsafe(f"{journal}: invalid removal entry")
        match cast(list[object], decoded):
            case [str(name), location]:
                path = Path(name)
                if ".." in path.parts or (path not in sidecars and not any(path.is_relative_to(root) for root in paths)):
                    raise _Unsafe(f"{journal}: a removal is outside the saved trees")
                if location is None and path in staged:
                    completed[path] = None
                elif isinstance(location, str):
                    capture = Path(location)
                    if (capture.parent.parent != path.parent or capture.name != path.name
                            or not re.fullmatch(r"\.removal-[a-f0-9]{32}", capture.parent.name)):
                        raise _Unsafe(f"{journal}: the captured path is invalid")
                    staged[path] = capture
                else:
                    raise _Unsafe(f"{journal}: a removal has no capture record")
            case _:
                raise _Unsafe(f"{journal}: invalid removal entry")
    captures: list[Path] = []
    for original, capture in staged.items():
        if _present(capture):
            captures.append(capture)
        elif not _present(original):
            completed[original] = None
    return tuple(completed), tuple(captures)


def _pending_result(paths: tuple[Path, ...], reasons: tuple[str, ...], pending_path: Path, pending: _Pending,
                    removed: tuple[Path, ...] = ()) -> WorktreePurgePending:
    kept = tuple(path for path in paths if _present(path))
    try:
        recorded, captured = _recorded_removals(_progress_file(pending_path, pending), paths, pending.sidecars)
    except (OSError, ValueError) as error:
        return WorktreePurgePending(kept, (*reasons, str(error)), removed)
    return WorktreePurgePending((*kept, *captured), (*reasons, *(f"kept at {path}" for path in captured)),
                                tuple(dict.fromkeys((*recorded, *removed))))


def _probe_lease(path: Path, findings: _Findings) -> None:
    try:
        if build_folder_lock.probe(path, Path("/"), lambda: build_folder_lock.NO_WAIT) == "held":
            findings.busy.append(f"folder lock held: {_sidecar_names(path)[1]}")
        with ExitStack() as probe, suppress(FileNotFoundError):
            if build_folders.hold_child_leases(path, probe, wait=False) is not None:
                findings.busy.append(f"{path}: a child folder lock is held or unreadable")
    except (OSError, ValueError) as error:
        findings.busy.append(str(error))


def _probe_sidecars(names: tuple[Path, ...]) -> dict[Path, build_folders.SidecarIdentity]:
    present: dict[Path, build_folders.SidecarIdentity] = {}
    for path in names:
        with suppress(FileNotFoundError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                present[path] = _sidecar_stamp(info)
    return present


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
    bounds = cleanup.CleanupBounds(Path.home().resolve(), root, frozenset({word}), assigned_output=output)
    points = removal_guard.platform_mount_points()
    _clear_mounts((checkout, output), points)
    for path in (checkout, output):
        if bounds.protects(path):
            raise _Unsafe(f"{path}: protected path")
    key = _record_key(record)
    pending_path = _pending_file(checkout)
    _canonical(pending_path.parent)
    saved_pending = pending = _read_pending(pending_path)
    saved = worktrees.checkout_record(checkout)
    if pending is not None and pending.record != key:
        if not pending.done or saved != record:
            raise _Unsafe("the pending removal belongs to a different worktree record")
        pending = None
    if pending is not None and pending.common != removal_guard.identity(repository.common_dir_status):
        raise _Unsafe("the saved Git repository changed")
    if pending is not None and pending.registration.parent != common / "worktrees":
        raise _Unsafe("the saved registration is outside the exact Git repository")
    if pending is not None and pending.done:
        paths = checkout, output, pending.registration
        if any(_present(path) for path in paths):
            raise _Unsafe("a replacement occupies a completed purge path")
        status.append(_CommitStatus(outside_main=0))
        return PurgedWorktree(*paths)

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
    if pending is not None and _recorded_removals(_progress_file(pending_path, pending), paths, pending.sidecars)[1]:
        return _pending_result(paths, ("a captured entry needs review",), pending_path, pending)
    if registration is not None:
        initial[entry] = removal_guard.identity(registration.git_dir_status)
    guard = cleanup.read_cleanup_guard(frozenset(paths), bounds, mount_reader=lambda: points)
    cleanup.require_safe_git_config(common, entry if registration is not None else common,
                                    checkout if registration is not None else repo, bounds)

    fds: list[int] = []
    leases: list[build_folders.FolderRemovalLease] = []
    marks = scratch.BusyMarkScope()
    if _present(checkout) and not stack.enter_context(scratch.busy_locks(
            checkout, create=False, scope=marks, inherited_fds=fds)):
        findings.busy.append(f"{checkout}: a busy mark is held or unreadable")
    claim: int | None = None
    claim_file = _claim_file(output, root)
    _canonical(claim_file)
    _claim_mounts(claim_file, root, points)
    with ExitStack() as probe:
        try:
            locks = stack if mode is PurgeMode.REMOVE else probe
            claim = locks.enter_context(build_folders.build_folder_claim_lock(
                output, root, exclusive=True, create=mode is PurgeMode.REMOVE and pending is None))
            if claim is not None:
                with build_folder_lock.open_folder_parent(_claim_path(output, root), root, create=False) as parent:
                    _check_claim(output, root, claim, parent)
                if mode is PurgeMode.REMOVE:
                    fds.append(claim)
            elif pending is not None and output in initial:
                findings.busy.append(f"{output}: the saved claim lock is absent")
        except build_folders.BuildFolderClaimHeld as error:
            findings.busy.append(str(error))
    if mode is PurgeMode.REMOVE:
        leases.extend(_lease(stack, path, fds, findings) for path in (checkout, output))
    else:
        claim = None
        _probe_lease(checkout, findings)
    transient = _transient_sidecars(leases)
    names = tuple(path for path in (*_sidecar_names(checkout), *_sidecar_names(output), claim_file)
                  if path not in transient)
    sidecars = (_sidecar_proofs(leases, claim_file, claim) if mode is PurgeMode.REMOVE else _probe_sidecars(names))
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
    try:
        cleanup.require_no_process_use(checkout, fds, other_folders=(output, entry))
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
                                            registration=path == entry)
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
            _git_changes(registration, repo, record.branch, findings, reason=reason, owner=owner)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            findings.review.append(str(error))
    head = ""
    commits: tuple[str, frozenset[str]] = "", frozenset()
    try:
        commits = _registration_commits(repo, registration, findings)
        head = _git_landing(repo, record.branch, record.base, reason, findings, status, commits)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        findings.review.append(str(error))
    if findings.review or findings.busy:
        if mode is PurgeMode.REPORT:
            _probe_lease(output, findings)
        result = findings.result(tuple(path for path in paths if _present(path)))
        assert result is not None
        if pending is not None:
            return _pending_result(paths, result.reasons, pending_path, pending)
        return result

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
        if ((worktrees.checkout_record(checkout) != saved)
                or removal_guard.identity(common.lstat()) != removal_guard.identity(repository.common_dir_status)):
            raise _Unsafe("the saved record or Git repository changed before removal")
        production_doc.require_removable_checkout(checkout, repo, record.branch)
        current = _registration(checkout, repository, record.branch, bounds, pending)
        if current != registration or (current is not None and
                removal_guard.identity(current.git_dir_status) != proofs[entry].identity):
            raise _Unsafe("the Git registration changed before removal")
        final = _Findings()
        if mode is PurgeMode.REMOVE:
            staff_path = staff.record_path().absolute()
            hold = BlockingIOError(f"staff lock held: {staff_path}.lock")
            try:
                staff_fd = stack.enter_context(build_folder_lock.hold_named_lock(
                    staff_path, Path("/"), mode=fcntl.LOCK_SH, create=True, busy=hold, changed=hold))
            except BlockingIOError as error:
                raise _InUse(str(error)) from error
            if staff_fd is not None:
                fds.append(staff_fd)
        elif isinstance(lock_status := staff.worktree_write_lock_status(), staff.StaffWorktreeWriteLockHeld):
            final.busy.append(f"staff lock held: {lock_status.lock}")
        current_owner = _staff_findings(record, layout, reason, paths, final)
        if current is not None:
            _git_locks(current, final)
            _git_changes(current, repo, record.branch, final, reason=reason, owner=current_owner)
        if _registration_commits(repo, current, final) != commits:
            final.review.append("the Git registration commits changed before removal")
        if _git(repo, "rev-parse", "--verify", f"refs/heads/{record.branch}").strip() != head:
            final.review.append("the branch tip changed before removal")
        for lease in leases:
            if isinstance(lease, build_folders.HeldFolderRemovalLease) and (
                    not build_folder_lock.parent_current(lease.folder, lease.directory)
                    or not build_folder_lock.lock_current(lease.folder, lease.directory, lease.descriptor)):
                final.busy.append(f"{lease.folder}: the held lock changed before removal")
        observed = (_sidecar_proofs(leases, claim_file, claim) if mode is PurgeMode.REMOVE else _probe_sidecars(names))
        _check_sidecars(names, observed,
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
            # A writer can open a file after this check or rename a directory through an ancestor.
            # Full protection needs exclusive access to the ancestors.
            # The final Git and worker scans hold the staff lock and can delay other staff writes.
            cleanup.require_no_process_use(checkout, fds, other_folders=(output, entry))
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
                               proofs.get(checkout, _AbsentTree()), proofs.get(output, _AbsentTree()), proofs[entry],
                               sidecars, secrets.token_hex(16))
            try:
                _write_pending(pending_path, pending)
            except AtomicDurabilityUnconfirmed:
                armed = True
                raise
            armed = True

    def record_removal(original: Path, captured: Path | None = None) -> None:
        if pending is None:
            raise _Unsafe("the pending record was not saved")
        _journal_removal(pending_path, pending, original, captured)

    try:
        if mode is PurgeMode.REPORT:
            stack.enter_context(worktrees.move_lock(create=False))
            if _read_pending(pending_path) != saved_pending:
                raise _Unsafe("the pending purge changed during the report")
            cleanup.check_protected_masks()
            if targets:
                first, *additional = targets
                removal_guard.check_cleanup(first.checked, first.approval, *additional)
            before_delete()
            cleanup.check_protected_masks()
            _probe_lease(output, findings)
            if findings.busy:
                raise _InUse("\n".join(findings.busy))
            return WorktreeWouldPurge(*paths)
        if targets:
            progress = removal_guard.RemovalProgress(record_removal, record_removal)
            first, *additional = (replace(target, approval=replace(target.approval, progress=progress))
                                  for target in targets)
            cleanup.remove_reviewed_entries(first.checked, first.approval, *additional, before_delete=arm)
        else:
            arm()
        if pending is None:
            raise _Unsafe("the pending record was not saved")
        return _finish(record, pending_path, pending, checkout, output, root, claim, leases, record_removal)
    except (_InUse, OSError, ValueError, RuntimeError, KeyboardInterrupt, removal_guard.Refused,
            production_doc.ProductionPathsError, subprocess.SubprocessError) as error:
        if armed and pending is not None:
            removed = error.deleted if isinstance(error, removal_guard.PartialCleanup) else ()
            return _pending_result(paths, (str(error) or type(error).__name__,), pending_path, pending, removed)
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
                stack.enter_context(worktrees.move_lock())
            result = _purge(record, reason, checkout, layout, stack, mode, status)
    except worktrees.WorktreeMoveLockHeld as error:
        result = WorktreeInUse(paths, (str(error),))
    except (OSError, ValueError, RuntimeError, removal_guard.Refused,
            production_doc.ProductionPathsError, worktrees.Refused, subprocess.SubprocessError) as error:
        result = WorktreeNeedsReview(paths, (str(error),))
        with suppress(OSError, ValueError):
            journal = _pending_file(checkout)
            pending = _read_pending(journal)
            if (pending is not None and not pending.done and pending.record == _record_key(record)
                    and pending.registration.parent == Path(record.repo) / ".git" / "worktrees"):
                result = _pending_result((*paths, pending.registration), (str(error),), journal, pending)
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


@dataclass(frozen=True)
class Nightly:
    """Retry the end records on this machine."""


type EndEvent = CheckpointPublication | Retirement | Nightly


@dataclass(frozen=True)
class EndResults:
    mode: PurgeMode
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
    record = read_record(path)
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
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _canonical(path.parent)
        _ = create_text_atomic(path, text)
    else:
        write_text_atomic(path, text, new_file_mode=0o600)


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
            record = read_record(file)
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


def _outside_main(record: WorktreeRecord, main_tips: dict[Path, str]) -> int | None:
    repo = Path(record.repo)
    try:
        _canonical(repo)
        if git_files.at(repo).toplevel != repo or _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
            return None
        if repo not in main_tips:
            main_tips[repo] = _origin_tips(repo, UnitRetirement(""))["refs/heads/main"]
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
        detail = f"{action} the checkout, output {result.output}, and registration {result.registration}."
    else:
        action = "Purge pending" if isinstance(result, WorktreePurgePending) else (
            "In use" if isinstance(result, WorktreeInUse) else "Needs review")
        detail = f"{action}. {'. '.join(result.reasons)}"
    return f"Pending publication on origin/main. {detail}" if defer else detail


def _retry_retirement(record: WorktreeRecord, reason: UnitRetirement) -> staff.StaffRow | None:
    owner = _unit_owner(record, staff.authority_snapshot())
    if owner is not None and (reason.unit in (owner.id, owner.name)
                             and (isinstance(owner.worktree, staff.RemovedWorktree)
                                  or isinstance(owner.worktree, staff.PresentWorktree)
                                  and reason.session and owner.current_session == reason.session)):
        return owner
    return None


def _end_one(path: Path, candidate: _PendingEnd, event: EndEvent, mode: PurgeMode,
             unused_days: int, main_tips: dict[Path, str]) -> PurgeResult:
    record = candidate.record
    checkout = Path(record.path)
    defer = (isinstance(event, CheckpointPublication) and event.reason.destination != "main")
    write = defer or mode is PurgeMode.REMOVE
    result: PurgeResult
    with ExitStack() as stack:
        if write:
            _canonical(path.parent)
            busy = BlockingIOError("another end check is in progress")
            _ = stack.enter_context(build_folder_lock.hold_named_lock(
                path.with_suffix(".lock"), Path("/"), mode=fcntl.LOCK_EX, create=mode is PurgeMode.REMOVE and not defer,
                busy=busy, changed=busy))
        try:
            saved = _read_end(path)
        except FileNotFoundError:
            saved = candidate
        reason = candidate.reason
        if (isinstance(event, Nightly) or
                isinstance(saved.reason, UnitRetirement) and not isinstance(event, Retirement)):
            reason = saved.reason
        elif isinstance(reason, PublishedCheckpoint) and isinstance(saved.reason, PublishedCheckpoint) and not reason.unit:
            reason = replace(reason, unit=saved.reason.unit)
        pending = replace(saved, reason=reason)
        if write and (pending != saved or not path.exists()):
            _write_end(path, pending, create=defer)
        effective_mode = PurgeMode.REPORT if defer else mode
        retry = not isinstance(event, Retirement) and isinstance(reason, UnitRetirement)
        owner = (_retry_retirement(record, reason)
                 if isinstance(reason, UnitRetirement) and (retry or effective_mode is PurgeMode.REMOVE) else None)
        if retry and owner is None:
            result = WorktreeInUse((checkout,), ("the unit retirement is no longer confirmed",))
        else:
            result = purge_finished_worktree(record, reason, effective_mode)
        if result.outside_main is None:
            result = replace(result, outside_main=_outside_main(record, main_tips))
        _end_report(checkout, record.branch, result.outside_main, _result_detail(result, defer))
        if effective_mode is PurgeMode.REMOVE and removed_checkout(result, checkout):
            if (owner is not None and isinstance(location := owner.worktree, staff.PresentWorktree)
                    and location.path == checkout):
                _ = staff.set_worktree(owner.id, staff.RemovedWorktree(location.machine, checkout,
                                                                     staff.ParkedBranch(record.branch)), expected=location)
            path.unlink()
            sync_folder(path.parent)
        elif mode is PurgeMode.REMOVE and isinstance(result, WorktreeNeedsReview):
            overdue = isinstance(event, Nightly) and time.time() - pending.saved_at > unused_days * 86400
            commits_only = result.on_destination and all(item.startswith("commit not on origin/main: ")
                                                         for item in result.reasons)
            if not commits_only or overdue:
                try:
                    _notice(pending, result)
                except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
                    _end_report(checkout, record.branch, result.outside_main, f"Could not send the review message. {error}")
    return result


def end_finished_worktrees(event: EndEvent) -> EndResults:
    """Record a lifecycle end, then check each worktree the event covers."""
    mode = PurgeMode.REPORT
    results: dict[Path, PurgeResult] = {}
    try:
        settings = conf.read_or_repository("build_folders")
        if settings.value("folders.purge_finished_worktrees", _parse_purge_switch, default=False, recover_invalid=False):
            mode = PurgeMode.REMOVE
        unused_days = settings.whole("folders.unused_days") if isinstance(event, Nightly) and mode is PurgeMode.REMOVE else 0
        repo = None if isinstance(event, Nightly) else worktrees.main_checkout(event.repo)
        candidates = (_pending_ends(repo) if isinstance(event, Nightly) or
                      isinstance(event, CheckpointPublication) and event.reason.destination == "main" else {})
        if isinstance(event, Retirement) and mode is PurgeMode.REMOVE:
            candidates = {path: pending for path, pending in _pending_ends(repo).items()
                          if isinstance(pending.reason, UnitRetirement) and pending.reason.unit == event.reason.unit}
        if not isinstance(event, Nightly):
            assert repo is not None
            candidates.update(_new_ends(repo, event))
    except (OSError, ValueError, staff.StaffRefused, worktrees.Refused, subprocess.SubprocessError) as error:
        folder = _end_folder() if isinstance(event, Nightly) else event.repo
        _end_report(folder, "", None, f"Could not read worktree end records. {error}")
        return EndResults(mode, results)
    main_tips: dict[Path, str] = {}
    for path, pending in candidates.items():
        record = pending.record
        checkout = Path(record.path)
        try:
            results[checkout] = _end_one(path, pending, event, mode, unused_days, main_tips)
        except (OSError, ValueError, RuntimeError, staff.StaffRefused, worktrees.Refused,
                removal_guard.Refused, subprocess.SubprocessError) as error:
            count = _outside_main(record, main_tips)
            results[checkout] = WorktreePurgePending((checkout,), (str(error),), outside_main=count)
            _end_report(checkout, record.branch, count, f"Purge pending. {error}")
    if isinstance(event, Nightly) and mode is PurgeMode.REMOVE:
        root = _end_folder()
        try:
            root = build_folders.build_root()
            for lock in remove_orphan_claim_locks(root):
                _end_report(lock, "none", 0, "Removed the orphan claim lock.")
        except (OSError, ValueError, removal_guard.Refused) as error:
            _end_report(root, "none", 0, f"Could not check orphan claim locks. {error}")
    return EndResults(mode, results)


def _parse_purge_switch(value: str) -> bool:
    if value not in ("true", "false"):
        raise ValueError("expected true or false")
    return value == "true"


def main() -> int:
    match sys.argv[1:]:
        case []:
            _ = end_finished_worktrees(Nightly())
        case ["--published-main", checkout, tip] if _oid(tip):
            _ = end_finished_worktrees(CheckpointPublication(Path(checkout), PublishedCheckpoint("main", tip)))
        case _:
            print("usage: purge [--published-main CHECKOUT COMMIT]", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
