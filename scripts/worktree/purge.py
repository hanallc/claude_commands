"""Remove one finished worktree and its assigned build output."""

from __future__ import annotations

from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import cast

from scripts.agents import remote
from scripts.disks import cleanup_old_folders as cleanup
from scripts.lib import build_folder_lock, build_folders, git_files, main_sync, removal_guard, scratch
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, sync_folder, write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.production import production_doc, staff
from scripts.worktree import worktrees
from scripts.worktree.worktree_records import MakeStage, RecordedWorktreeOutput, WorktreeRecord, state_folder


@dataclass(frozen=True)
class PublishedCheckpoint:
    """The published commit and its destination branch on origin."""

    destination: str
    tip: str


@dataclass(frozen=True)
class UnitRetirement:
    """The identity of the unit whose members stopped for retirement."""

    unit: str


@dataclass(frozen=True)
class PurgedWorktree:
    checkout: Path
    output: Path
    registration: Path


@dataclass(frozen=True)
class WorktreeInUse:
    kept: tuple[Path, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class WorktreeNeedsReview:
    kept: tuple[Path, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class WorktreePurgePending:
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
class _Pending:
    record: str
    common: removal_guard.Identity
    registration: Path
    checkout: _TreeProof | None
    output: _TreeProof | None
    entry: _TreeProof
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

    def tree(value: object) -> _TreeProof | None:
        if value is None:
            return None
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            fingerprint = fields.get("fingerprint")
            if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return _TreeProof(identity(fields.get("parent")), identity(fields.get("identity")), fingerprint)
        raise _Unsafe(f"{path}: invalid saved tree proof")

    if isinstance(data, dict):
        fields = cast(dict[str, object], data)
        match fields:
            case {"version": 1, "record": str(key), "common": common, "registration": str(registration),
                  "checkout": checkout, "output": output, "entry": entry, "done": bool(done)}:
                if (proof := tree(entry)) is not None:
                    return _Pending(key, identity(common), Path(registration), tree(checkout), tree(output), proof, done)
            case _:
                pass
    raise _Unsafe(f"{path}: invalid pending purge record")


def _write_pending(path: Path, pending: _Pending) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _canonical(path.parent)
    fields = {**asdict(pending), "version": 1, "registration": str(pending.registration)}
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


def _paths_overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _git(path: Path, *args: str, fetch: bool = False, accepted: tuple[int, ...] = (0,)) -> str:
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
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="surrogateescape",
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
    if tips.keys() != names:
        raise _Unsafe("origin did not advertise every required branch")
    # Fetch the advertised objects without changing a branch, a tag, or FETCH_HEAD.
    _ = _git(repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune", "--no-prune-tags",
             "--no-recurse-submodules", "--no-auto-maintenance", "--no-write-commit-graph", "--refmap=",
             "--", "origin", *sorted(set(tips.values())), fetch=True)
    return tips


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


def _staff_findings(record: WorktreeRecord, layout: RecordedWorktreeOutput, reason: EndReason,
                    paths: tuple[Path, ...], findings: _Findings) -> None:
    try:
        membership = staff.authority_snapshot()
        lock = staff.worktree_write_lock_status()
    except (OSError, ValueError, staff.StaffRefused) as error:
        findings.busy.append(f"cannot check staff ownership: {error}")
        return
    if isinstance(lock, staff.StaffWorktreeWriteLockHeld):
        findings.busy.append(f"staff lock held: {lock.lock}")
    owner = membership.owner_of(record.owner)
    if owner is None:
        legacy = [row for row in membership.find(kind="unit") if row.name == record.owner]
        if len(legacy) == 1:
            owner = legacy[0]
    if (owner is None or owner.kind != "unit" or owner.name != layout.unit or
            isinstance(reason, UnitRetirement) and reason.unit not in (owner.id, owner.name)):
        findings.review.append("the end event does not match the recorded owning unit")
    machine = remote.local_machine()
    for row in membership.all_rows:
        location = row.worktree
        if (isinstance(location, staff.PresentWorktree) and location.machine.casefold() == machine.casefold()
                and any(_paths_overlap(location.path.resolve(), path) for path in paths)):
            if (isinstance(reason, UnitRetirement) and owner is not None
                    and (row.id == owner.id or row.reports_to(owner.id))):
                continue
            findings.busy.append(f"staff row {row.name} holds {location.path}")


def _git_locks(checkout: git_files.Checkout, findings: _Findings) -> None:
    entry = checkout.git_dir
    if _present(entry / "locked"):
        findings.busy.append("git worktree locked")
    for folder in dict.fromkeys((entry, checkout.common_dir)):
        for lock in sorted(folder.glob("*.lock")):
            findings.busy.append(f"Git lock held: {lock}")
    for lock in sorted((checkout.common_dir / "refs").rglob("*.lock")):
        findings.busy.append(f"Git lock held: {lock}")


def _git_changes(checkout: git_files.Checkout, repo: Path, branch: str, findings: _Findings) -> None:
    path, entry = checkout.toplevel, checkout.git_dir
    for state in ("rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                  "REVERT_HEAD", "sequencer", "BISECT_START"):
        if _present(entry / state):
            findings.review.append(f"unfinished Git operation: {state}")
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
    findings.review.extend(f"untracked: {name}" for name in others.split("\0") if name and name != "target")
    tracked = _git(path, "ls-files", "-v", "-z")
    findings.review.extend(f"unverified index entry: {item[2:]}" for item in tracked.split("\0")
                           if item and (item[0] == "S" or item[0].islower()))


def _git_landing(repo: Path, branch: str, base: str, reason: EndReason, findings: _Findings) -> str:
    head = _git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}").strip()
    if not _oid(head) or _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise _Unsafe("cannot verify complete Git history")
    tips = _origin_tips(repo, reason)
    main = tips["refs/heads/main"]
    commits = _git(repo, "rev-list", head, "--not", main).splitlines()
    findings.review.extend(f"commit not on origin/main: {commit}" for commit in commits)
    if isinstance(reason, PublishedCheckpoint):
        if not _oid(reason.tip) or not _oid(base):
            raise _Unsafe("the checkpoint or recorded base is not a commit ID")
        if not _git(repo, "rev-list", "-n", "1", head, "--not", base).strip():
            findings.review.append("the worktree has no commit of its own")
        destination = tips[f"refs/heads/{reason.destination}"]
        if _git(repo, "rev-list", "-n", "1", reason.tip, "--not", destination).strip():
            findings.review.append("the checkpoint commit is absent from its origin branch")
        if (not commits or reason.destination != "main") and _git(
                repo, "rev-list", "-n", "1", head, "--not", reason.tip).strip():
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


def _remove_claim(path: Path, root: Path, held: int, *, expected: removal_guard.Identity | None = None) -> bool:
    lock = _claim_path(path, root)
    with build_folder_lock.open_folder_parent(lock, root, create=False) as parent:
        if (expected is not None and removal_guard.identity(os.fstat(held)) != expected
                or not build_folder_lock.parent_current(lock, parent)
                or not build_folder_lock.lock_current(lock, parent, held)
                or _present(path)):
            return False
        os.unlink(lock.name + ".lock", dir_fd=parent)
        os.fsync(parent)
        return True


def remove_orphan_claim_locks(root: Path) -> tuple[Path, ...]:
    """Remove only absent folders' claim files that can be locked."""
    _canonical(root)
    claims = root / _CLAIM_FOLDER
    _canonical(claims)
    _managed_mac_paths(Path.home().resolve(), (root, claims))
    _clear_mounts((claims,), removal_guard.platform_mount_points())
    removed: list[Path] = []
    for folder, _children, names in os.walk(claims, followlinks=False):
        for name in sorted(names):
            if not name.endswith(".lock") or name.removesuffix(".lock") in ("", ".", "..", ".nested-claims"):
                continue
            file = Path(folder) / name
            path = root / file.relative_to(claims).with_name(name.removesuffix(".lock"))
            with suppress(OSError, ValueError):
                expected = removal_guard.identity(file.lstat())
                if _present(path):
                    continue
                _canonical(path)
                with build_folders.build_folder_claim_lock(path, root, exclusive=True, create=False) as held:
                    if held is not None and _remove_claim(path, root, held, expected=expected):
                        removed.append(file)
    return tuple(removed)


def _finish(record: WorktreeRecord, pending_path: Path, pending: _Pending, checkout: Path,
            output: Path, root: Path, claim: int | None,
            sidecars: dict[build_folders.HeldFolderRemovalLease, dict[str, build_folders.SidecarIdentity]],
            ) -> PurgedWorktree:
    paths = checkout, output, pending.registration
    if any(_present(path) for path in paths):
        raise _Unsafe("a checked path is still present")
    for parent in dict.fromkeys(path.parent for path in paths):
        with suppress(FileNotFoundError):
            sync_folder(parent)
    for lease, expected in sidecars.items():
        removed = lease.unlink_matching_sidecars(expected, reject_parent_links=True)
        if any(_present(lease.folder.with_name(name)) for name in expected.keys() - removed):
            raise _Unsafe(f"{lease.folder}: a lease sidecar changed")
    if claim is not None and not _remove_claim(output, root, claim):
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
    return PurgedWorktree(*paths)


def _pending_result(paths: tuple[Path, ...], reasons: tuple[str, ...],
                    removed: tuple[Path, ...] = ()) -> WorktreePurgePending:
    kept = tuple(path for path in paths if _present(path))
    return WorktreePurgePending(kept, reasons, removed or tuple(path for path in paths if path not in kept))


def _purge(record: WorktreeRecord, reason: EndReason, checkout: Path,
           layout: RecordedWorktreeOutput, stack: ExitStack) -> PurgeResult:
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
    if repository.git_dir != common or common != repo / ".git" or _paths_overlap(common, checkout):
        raise _Unsafe("the saved repository must name the main checkout")
    production_doc.require_removable_checkout(checkout, repo, record.branch)

    _canonical(output)
    root = build_folders.build_root()
    _canonical(root)
    checked_output = worktrees.checked_output(layout)
    word = build_folders.repo_word(repo)
    if checked_output != build_folders.output_path(word, layout.unit, layout.short_name):
        raise _Unsafe("the assigned output belongs to a different repository")
    if _paths_overlap(checkout, output) or _paths_overlap(repo, output):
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
    pending = _read_pending(pending_path)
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
        return PurgedWorktree(*paths)

    initial = {path: removal_guard.identity(path.lstat()) for path in (checkout, output) if _present(path)}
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
    if registration is not None:
        initial[entry] = removal_guard.identity(registration.git_dir_status)
    guard = cleanup.read_cleanup_guard(frozenset(paths), bounds, mount_reader=lambda: points)
    cleanup.require_safe_git_config(common, entry if registration is not None else common,
                                    checkout if registration is not None else repo, bounds)

    fds: list[int] = []
    leases: list[build_folders.FolderRemovalLease] = [_lease(stack, checkout, fds, findings)]
    marks = scratch.BusyMarkScope()
    if _present(checkout) and not stack.enter_context(scratch.busy_locks(
            checkout, create=False, scope=marks, inherited_fds=fds)):
        findings.busy.append(f"{checkout}: a busy mark is held or unreadable")
    claim: int | None = None
    try:
        claim = stack.enter_context(build_folders.build_folder_claim_lock(output, root, exclusive=True))
        if claim is not None:
            fds.append(claim)
    except build_folders.BuildFolderClaimHeld as error:
        findings.busy.append(str(error))
    leases.append(_lease(stack, output, fds, findings))
    sidecars = {lease: lease.sidecar_identities() for lease in leases
                if isinstance(lease, build_folders.HeldFolderRemovalLease)}
    if _present(output):
        cargo_locks = worktrees.hold_idle_target(output, stack)
        if isinstance(cargo_locks, str):
            findings.busy.append(cargo_locks)
        else:
            fds.extend(cargo_locks)
    _staff_findings(record, layout, reason, paths, findings)
    if registration is not None:
        _git_locks(registration, findings)
    try:
        cleanup.require_no_process_use(checkout, fds, other_folders=(output, entry))
    except removal_guard.ChangedEntry as error:
        findings.busy.append(str(error))

    targets: list[removal_guard.CleanupTarget] = []
    proofs: dict[Path, _TreeProof] = {}
    trees: dict[Path, cleanup.CleanupTree] = {}
    for path, previous in zip(paths, (pending.checkout, pending.output, pending.entry)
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

    head = ""
    for check in ("changes", "landing"):
        try:
            if check == "changes" and registration is not None:
                _git_changes(registration, repo, record.branch, findings)
            if check == "landing":
                head = _git_landing(repo, record.branch, record.base, reason, findings)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            findings.review.append(str(error))
    if result := findings.result(tuple(path for path in paths if _present(path))):
        if pending is not None:
            return _pending_result(paths, result.reasons)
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
        _staff_findings(record, layout, reason, paths, final)
        if current is not None:
            _git_locks(current, final)
            _git_changes(current, repo, record.branch, final)
        if _git(repo, "rev-parse", "--verify", f"refs/heads/{record.branch}").strip() != head:
            final.review.append("the branch tip changed before removal")
        for lease in leases:
            if isinstance(lease, build_folders.HeldFolderRemovalLease) and (
                    not build_folder_lock.parent_current(lease.folder, lease.directory)
                    or not build_folder_lock.lock_current(lease.folder, lease.directory, lease.descriptor)):
                final.busy.append(f"{lease.folder}: the held lock changed before removal")
        for lease, expected in sidecars.items():
            if lease.sidecar_identities() != expected:
                final.busy.append(f"{lease.folder}: a lease sidecar changed before removal")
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
            cleanup.require_no_process_use(checkout, fds, other_folders=(output, entry))
        except removal_guard.ChangedEntry as error:
            raise _InUse(str(error)) from error

    armed = pending is not None

    def arm() -> None:
        nonlocal pending, armed
        before_delete()
        if pending is None:
            pending = _Pending(key, removal_guard.identity(repository.common_dir_status), entry,
                               proofs.get(checkout), proofs.get(output), proofs[entry])
            try:
                _write_pending(pending_path, pending)
            except AtomicDurabilityUnconfirmed:
                armed = True
                raise
            armed = True

    try:
        if targets:
            first, *additional = targets
            cleanup.remove_reviewed_entries(first.checked, first.approval, *additional, before_delete=arm)
        else:
            arm()
        if pending is None:
            raise _Unsafe("the pending record was not saved")
        return _finish(record, pending_path, pending, checkout, output, root, claim, sidecars)
    except (_InUse, OSError, ValueError, RuntimeError, KeyboardInterrupt, removal_guard.Refused,
            production_doc.ProductionPathsError, subprocess.SubprocessError) as error:
        if armed:
            removed = error.deleted if isinstance(error, removal_guard.PartialCleanup) else ()
            return _pending_result(paths, (str(error) or type(error).__name__,), removed)
        if isinstance(error, _InUse):
            return WorktreeInUse(paths, (str(error),))
        return WorktreeNeedsReview(paths, (str(error),))


def purge_finished_worktree(record: WorktreeRecord, reason: EndReason) -> PurgeResult:
    """Remove a finished pair or return the reasons that keep it."""
    checkout = Path(record.path)
    if not isinstance(layout := record.layout, RecordedWorktreeOutput):
        return WorktreeNeedsReview((checkout,), ("the worktree has no assigned output",))
    paths = checkout, layout.output
    try:
        with worktrees.move_lock(), ExitStack() as stack:
            return _purge(record, reason, checkout, layout, stack)
    except worktrees.WorktreeMoveLockHeld as error:
        return WorktreeInUse(paths, (str(error),))
    except (OSError, ValueError, RuntimeError, removal_guard.Refused,
            production_doc.ProductionPathsError, worktrees.Refused, subprocess.SubprocessError) as error:
        return WorktreeNeedsReview(paths, (str(error),))
