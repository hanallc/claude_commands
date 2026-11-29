"""Prove worktree purge against private Git repositories and build folders."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import ClassVar, Literal, Protocol, cast, override
import unittest
from unittest import mock

from scripts.agents import remote
from scripts.disks import cleanup_old_folders
from scripts.lib import build_folders, git_files, process_start, removal_guard
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lib.test_build_folders_bwrap_mounts import ToolFolderMountRemovalTests
from scripts.lint import tmp_sweep
from scripts.lint.test_removal_bwrap import PROBE_OUTSIDE
from scripts.production import production_doc
from scripts.worktree import purge, worktree_records, worktrees

REPO = "proof"
UNIT = "unit"
OWNER = "22222222-2222-4222-8222-222222222222"
OTHER_OWNER = "44444444-4444-4444-8444-444444444444"
PAYLOAD = b"keep the fixture content\n"
SEED = """
import sys

sys.path.insert(0, sys.argv[1])
from scripts.worktree.test_purge_bwrap import seed_origin

seed_origin()
"""
PROVE = """
import sys

sys.path.insert(0, sys.argv[1])
from scripts.worktree.test_purge_bwrap import prove_case

prove_case(sys.argv[2], sys.argv[3:])
"""


def git(repo: Path, *args: str, status: int = 0) -> str:
    command = ["git", "-C", str(repo), *args]
    result = subprocess.run(command, check=False, text=True, capture_output=True, timeout=60)
    assert result.returncode == status, (shlex.join(command), result.returncode, result.stdout, result.stderr)
    return result.stdout.strip()


def origin() -> Path:
    return Path.home() / "remotes/proof.git"


def seed_origin() -> None:
    home = Path.home()
    env = fixture_git_environment(home)
    os.environ.update(env)
    os.environ.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
    with (home / "git-config").open("a") as config:
        _ = config.write("[core]\n\thooksPath = /dev/null\n[init]\n\ttemplateDir =\n")
    origin().parent.mkdir()
    _ = git(home, "init", "--bare", "-b", "main", str(origin()))
    seed = home / "seed"
    _ = git(home, "init", "-b", "main", str(seed))
    data = seed / "tracked.txt"
    _ = data.write_text("base\n")
    _ = git(seed, "add", "tracked.txt")
    _ = git(seed, "commit", "-m", "Base")
    _ = git(seed, "branch", "production")
    _ = git(seed, "switch", "-c", "side")
    _ = (seed / "landed.txt").write_text("landed\n")
    _ = git(seed, "add", "landed.txt")
    _ = git(seed, "commit", "-m", "Landed change")
    _ = git(seed, "switch", "-c", "other", "production")
    _ = data.write_text("other branch\n")
    _ = git(seed, "commit", "-am", "Other branch")
    _ = git(seed, "switch", "main")
    _ = data.write_text("main\n")
    _ = git(seed, "commit", "-am", "Main change")
    _ = git(seed, "merge", "--no-ff", "-m", "Land side", "side")
    _ = git(seed, "branch", "source")
    _ = git(seed, "push", str(origin()), "main", "other", "production", "source")


@dataclass(frozen=True)
class Tree:
    checkout: Path
    output: Path
    entry: Path
    claim: Path
    record_path: Path
    record: worktree_records.WorktreeRecord


type Entry = tuple[str, int, int, int, bytes | str]
type Contents = tuple[Entry, ...]


def contents(path: Path) -> Contents:
    """Record identities and contents without following links."""
    if not os.path.lexists(path):
        return ()
    entries: list[Entry] = []

    def visit(current: Path) -> None:
        info = current.lstat()
        data: bytes | str = ""
        if current.is_symlink():
            data = str(current.readlink())
        elif current.is_file():
            data = current.read_bytes()
        entries.append((str(current.relative_to(path)), info.st_dev, info.st_ino, info.st_mode, data))
        if not current.is_symlink() and current.is_dir():
            for child in sorted(current.iterdir()):
                visit(child)

    visit(path)
    return tuple(entries)


def canary(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(PAYLOAD)


def refs(repo: Path) -> str:
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


class Fixture:
    def __init__(self, name: str) -> None:
        self.name: str = name
        self.root: Path = Path.home() / "cases" / name
        self.root.mkdir(parents=True)
        self.main: Path = self.root / REPO
        _ = git(self.root, "clone", "--no-local", str(origin()), str(self.main))
        self.tip: str = git(self.main, "rev-parse", "refs/remotes/origin/main")
        self.base: str = git(self.main, "rev-parse", "refs/remotes/origin/production")
        exclude = self.main / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        _ = exclude.write_text("/target\n")
        self.tree: Tree = self.make_tree(name)
        self.sibling: Path = self.tree.output.with_name(f"{name}-sibling")
        self.sentinels: tuple[Path, ...] = (
            self.sibling / "payload",
            self.tree.output.parents[1] / f"{name}-build-canary",
            self.tree.checkout.parents[1] / f"{name}-workspace-canary",
            self.root / "payload",
        )
        for path in self.sentinels:
            canary(path)
        self.origin_refs: str = refs(origin())
        self.main_head: str = git(self.main, "rev-parse", "HEAD")
        self.main_id: os.stat_result = self.main.stat()

    def make_tree(self, short: str, *, unit: str = UNIT, start: str = "refs/remotes/origin/main") -> Tree:
        branch = f"{unit}/{short}"
        checkout = build_folders.worktree_path(REPO, unit, short)
        output = build_folders.output_path(REPO, unit, short)
        checkout.parent.mkdir(parents=True, exist_ok=True)
        _ = git(self.main, "worktree", "add", "-b", branch, str(checkout), start)
        canary(output / "payload")
        (checkout / "target").symlink_to(output, target_is_directory=True)
        root = build_folders.build_root()
        with build_folders.build_folder_claim_lock(output, root, exclusive=True):
            pass
        lock = root / ".build-claim-locks" / output.relative_to(root)
        record = worktree_records.WorktreeRecord(
            1, str(checkout), branch, str(self.main), self.base, "main", OWNER if unit == UNIT else OTHER_OWNER,
            "2026-11-29T17:00:00+00:00",
            worktree_records.RecordedWorktreeOutput(unit, short, output),
        )
        worktrees.write_record(record)
        return Tree(checkout, output, git_files.at(checkout).git_dir, lock.with_suffix(".lock"),
                    worktree_records.record_file(checkout), record)

    def checkpoint(self) -> purge.PublishedCheckpoint:
        return purge.PublishedCheckpoint("main", self.tip)

    def retirement(self) -> purge.UnitRetirement:
        return purge.UnitRetirement(OWNER)

    def keep_paths(self, tree: Tree) -> tuple[Path, ...]:
        return (*self.removal_paths(tree), *self.sentinels)

    def removal_paths(self, tree: Tree) -> tuple[Path, ...]:
        return (tree.checkout, tree.output, tree.entry, tree.claim, tree.record_path,
                build_folders.lease_path(tree.output), tree.output.with_suffix(".lock"))

    def verify_survivors(self) -> None:
        assert refs(origin()) == self.origin_refs, "purge changed the origin refs"
        assert os.path.samestat(self.main.stat(), self.main_id), "purge replaced the main checkout"
        assert git(self.main, "rev-parse", "HEAD") == self.main_head
        assert git(self.main, "status", "--porcelain", "--untracked-files=all") == ""
        for sentinel in self.sentinels:
            assert sentinel.read_bytes() == PAYLOAD, sentinel

    def verify_removed(self, tree: Tree) -> None:
        for path in self.removal_paths(tree):
            assert not os.path.lexists(path), f"purge left {path}"
        registrations = git(self.main, "worktree", "list", "--porcelain", "-z").split("\0")
        assert f"worktree {tree.checkout}" not in registrations, registrations
        self.verify_survivors()

    def expect_purged(self, tree: Tree, reason: purge.PublishedCheckpoint | purge.UnitRetirement) -> None:
        before = refs(self.main)
        result = purge.purge_finished_worktree(tree.record, reason)
        assert result == purge.PurgedWorktree(tree.checkout, tree.output, tree.entry), result
        self.verify_removed(tree)
        assert refs(self.main) == before, "purge changed the local refs"

    def expect_kept(self, result_type: type[object], *reasons: str,
                    tree: Tree | None = None, record: worktree_records.WorktreeRecord | None = None,
                    reason: purge.PublishedCheckpoint | purge.UnitRetirement | None = None) -> None:
        tree = self.tree if tree is None else tree
        paths = self.keep_paths(tree)
        before = tuple(map(contents, paths))
        local_refs = refs(self.main)
        registrations = git(self.main, "worktree", "list", "--porcelain", "-z")
        result = purge.purge_finished_worktree(record or tree.record, reason or self.checkpoint())
        assert type(result) is result_type, result
        assert isinstance(result, (purge.WorktreeNeedsReview, purge.WorktreeInUse, purge.WorktreePurgePending))
        assert tuple(result.reasons) == reasons, result
        for path, wanted in zip(paths, before, strict=True):
            assert contents(path) == wanted, f"purge changed {path}"
        assert refs(self.main) == local_refs, "purge changed the local refs"
        assert git(self.main, "worktree", "list", "--porcelain", "-z") == registrations
        self.verify_survivors()

    @contextmanager
    def staff_path(self, name: str, *, kind: str = "unit", **fields: object) -> Generator[None]:
        path = Path(os.environ["STAFF_FILE"])
        original = path.read_text()
        data = cast(dict[str, list[dict[str, object]]], json.loads(original))
        row = next(row for row in data["rows"] if row["name"] == name and row["kind"] == kind)
        row.update(fields)
        _ = path.write_text(json.dumps(data))
        try:
            yield
        finally:
            _ = path.write_text(original)


@contextmanager
def process_using(path: Path, mode: Literal["cwd", "file", "lock"]) -> Generator[int]:
    program = (
        "import fcntl, os, sys\n"
        "if sys.argv[2] == 'cwd':\n"
        "    os.chdir(sys.argv[1])\n"
        "else:\n"
        "    opened = open(sys.argv[1], 'rb')\n"
        "    if sys.argv[2] == 'lock':\n"
        "        fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "print('ready', flush=True)\n"
        "sys.stdin.buffer.read()\n"
    )
    with subprocess.Popen([sys.executable, "-B", "-c", program, str(path), mode],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout is not None and child.stdin is not None
        try:
            assert child.stdout.readline() == "ready\n"
            yield child.pid
        finally:
            child.stdin.close()


@contextmanager
def live_lease_owner() -> Generator[tuple[int, str]]:
    if sys.platform != "darwin":
        pid = os.getpid()
        owner = process_start.process_start(pid)
        assert isinstance(owner, process_start.Started), owner
        yield pid, owner.start
        return

    pid_text, start = (Path.home() / "lease-witness").read_text().splitlines()
    pid = int(pid_text)
    read_start = process_start.process_start

    def witnessed_start(candidate: int, *,
                        budget: process_start.ProcessReadBudget = process_start.STANDARD_PROCESS_READ_BUDGET,
                        ) -> process_start.ProcessStart:
        if candidate != pid:
            return read_start(candidate, budget=budget)
        os.kill(candidate, 0)
        return process_start.Started(start)

    with mock.patch.object(process_start, "process_start", witnessed_start):
        yield pid, start


def prove_case(case: str, variants: list[str]) -> None:
    os.environ.update(
        GIT_CONFIG_GLOBAL=str(Path.home() / "git-config"), GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file",
    )
    failures: list[Exception] = []
    for variant in variants or [""]:
        try:
            fixture = Fixture(f"{case}-{variant}" if variant else case)
            run_case(fixture, case, variant)
        except Exception as error:
            error.add_note(f"Case: {case}, variant: {variant or 'default'}")
            failures.append(error)
    if failures:
        raise ExceptionGroup(case, failures)


def run_case(fixture: Fixture, case: str, variant: str) -> None:
    tree = fixture.tree
    checkout, output = tree.checkout, tree.output
    review, in_use = purge.WorktreeNeedsReview, purge.WorktreeInUse
    match case:
        case "landed":
            fixture.expect_purged(tree, fixture.checkpoint())
        case "retired":
            primary = fixture.make_tree("worktree")
            other = fixture.make_tree("other-unit", unit="other")
            numbered = output.with_name("1")
            canary(numbered / "payload")
            untouched = (*fixture.keep_paths(other), numbered)
            before = tuple(map(contents, untouched))
            active = {"machine": remote.local_machine(), "path": str(primary.checkout), "state": "present"}
            with fixture.staff_path(UNIT, worktree=active):
                for candidate in (primary, tree):
                    saved = replace(candidate.record, base=fixture.tip)
                    worktrees.write_record(saved)
                    fixture.expect_purged(replace(candidate, record=saved), fixture.retirement())
            assert tuple(map(contents, untouched)) == before
        case "staged" | "unstaged":
            _ = (checkout / "tracked.txt").write_bytes(PAYLOAD)
            if case == "staged":
                _ = git(checkout, "add", "tracked.txt")
            fixture.expect_kept(review, f"{case}: tracked.txt")
        case "untracked":
            canary(checkout / "new/file")
            _ = (fixture.main / ".git/info/exclude").write_text("/target\n/cache/\n")
            canary(checkout / "cache/ignored")
            fixture.expect_kept(review, "untracked: cache/ignored", "untracked: new/file")
        case "unpushed":
            _ = git(checkout, "commit", "--allow-empty", "-m", "Local work")
            head = git(checkout, "rev-parse", "HEAD")
            assert git(fixture.main, "for-each-ref", "--contains", head, "refs/remotes") == ""
            fixture.expect_kept(review, f"commit not on origin/main: {head}")
        case "remote-only":
            _ = git(checkout, "reset", "--hard", "origin/other")
            head = git(checkout, "rev-parse", "HEAD")
            assert head == git(origin(), "rev-parse", "refs/heads/other")
            fixture.expect_kept(review, f"commit not on origin/main: {head}")
        case "different-checkpoint":
            assert fixture.tip == git(origin(), "rev-parse", "refs/heads/source")
            reason = purge.PublishedCheckpoint("production", fixture.base)
            fixture.expect_kept(review, "the published checkpoint does not contain the worktree on the destination branch",
                                reason=reason)
        case "unpublished-merge":
            parents = git(fixture.main, "show", "-s", "--format=%P", "origin/main").split()
            assert len(parents) == 2
            for parent in parents:
                _ = git(fixture.main, "merge-base", "--is-ancestor", parent, "origin/main")
            head = git(checkout, "commit-tree", "HEAD^{tree}", "-p", parents[0], "-p", parents[1], "-m", "Other merge")
            _ = git(checkout, "reset", "--hard", head)
            fixture.expect_kept(review, f"commit not on origin/main: {head}")
        case "git-state":
            match variant:
                case "stash":
                    clean = git(checkout, "rev-parse", "HEAD^{tree}")
                    index = git(checkout, "commit-tree", clean, "-p", "HEAD", "-m", f"index on {tree.record.branch}")
                    stash = git(checkout, "commit-tree", clean, "-p", "HEAD", "-p", index, "-m", "Saved fixture edit")
                    _ = git(checkout, "update-ref", "--create-reflog", "-m", f"On {tree.record.branch}: Saved edit",
                        "refs/stash", stash)
                    fixture.expect_kept(review, f"stash for branch {tree.record.branch}")
                case "rebase":
                    (tree.entry / "rebase-merge").mkdir()
                    _ = (tree.entry / "rebase-merge/head-name").write_text(f"refs/heads/{tree.record.branch}\n")
                    fixture.expect_kept(review, "unfinished Git operation: rebase-merge")
                case "lock":
                    _ = git(fixture.main, "worktree", "lock", "--reason", "fixture lock", str(checkout))
                    fixture.expect_kept(in_use, "git worktree locked")
                case "detached":
                    _ = git(checkout, "switch", "--detach", "HEAD")
                    fixture.expect_kept(review, f"HEAD is detached or does not name the recorded branch {tree.record.branch}")
                case _:
                    raise AssertionError(variant)
        case "checkout-in-use":
            if variant == "staff":
                worktree = {"machine": remote.local_machine(), "path": str(checkout), "state": "present"}
                with fixture.staff_path(UNIT, worktree=worktree):
                    fixture.expect_kept(in_use, f"staff row {UNIT} holds {checkout}")
            else:
                path = checkout if variant == "cwd" else checkout / "tracked.txt"
                with process_using(path, "cwd" if variant == "cwd" else "file") as pid:
                    action = tmp_sweep.WORKS_IN if variant == "cwd" else tmp_sweep.HOLDS_FILE
                    fixture.expect_kept(in_use, f"pid {pid} {action}")
        case "output-in-use":
            if variant == "lease":
                with live_lease_owner() as (pid, start):
                    _ = build_folders.lease_path(output).write_text(json.dumps({"pid": pid, "process_start": start}))
                    fixture.expect_kept(in_use, f"{output}: lease PID {pid} is still running")
            elif variant == "child":
                (output / "child").mkdir()
                lock = output / "child.lock"
                lock.touch()
                # Prove that the lock alone blocks removal when the process scan reports no use.
                with (process_using(lock, "lock"), mock.patch.object(
                        cleanup_old_folders, "process_uses", return_value=cleanup_old_folders.CleanupProcessReview())):
                    fixture.expect_kept(in_use, f"folder lock held: {lock}")
            else:
                expect_incomplete_process_scan(fixture)
        case "wrong-checkout":
            if variant == "main":
                record = replace(tree.record, path=str(fixture.main), branch="main")
                fixture.expect_kept(review, "expected a linked checkout with a recorded branch", record=record)
            elif variant == "protected":
                document = fixture.root / "proof.md"
                _ = document.write_text(f"- **Showrunner checkout:** {checkout}\n")
                with fixture.staff_path("proof", kind="showrunner",
                                        doc={"machine": remote.local_machine(), "path": str(document), "state": "live"}):
                    assert checkout in {candidate.path for candidate in production_doc.protected_checkouts()}
                    fixture.expect_kept(review, f"{checkout}: contains protected production checkout {checkout}")
            else:
                record = replace(tree.record, branch="unit/other")
                worktrees.write_record(record)
                fixture.expect_kept(review, f"HEAD is detached or does not name the recorded branch {record.branch}",
                                    record=record)
        case "wrong-output":
            if variant == "unassigned":
                record = replace(tree.record, layout=worktree_records.UnassignedOutput())
                fixture.expect_kept(review, "the worktree has no assigned output", record=record)
            elif variant == "link":
                other = fixture.make_tree("link-peer", unit="other")
                before = contents(other.checkout)
                target = checkout / "target"
                target.unlink()
                target.symlink_to(other.checkout, target_is_directory=True)
                fixture.expect_kept(review, f"{target}: the link does not match the assigned output")
                assert contents(other.checkout) == before
            else:
                expect_replacement(fixture, output)
        case "unsafe-path":
            if variant == "parent":
                parent = checkout.parent
                original = parent.with_name("linked-unit")
                _ = parent.rename(original)
                parent.symlink_to(original, target_is_directory=True)
                try:
                    fixture.expect_kept(review, f"{checkout}: expected an absolute path without links or aliases")
                finally:
                    parent.unlink()
                    _ = original.rename(parent)
            elif variant == "alias":
                alias = checkout.parent / ".." / checkout.parent.name / checkout.name
                fixture.expect_kept(review, f"{alias}: expected an absolute path without links or aliases",
                                    record=replace(tree.record, path=str(alias)))
            else:
                original = output.with_name("original-output")
                _ = output.rename(original)
                output.symlink_to(fixture.sibling, target_is_directory=True)
                fixture.expect_kept(review, f"{output}: expected an absolute path without links or aliases")
                assert (original / "payload").read_bytes() == PAYLOAD
        case "mount":
            mount = output if variant == "output" else output / "mounted"
            assert mount in removal_guard.platform_mount_points(), f"fixture did not mount {mount}"
            canary(mount / "mounted-canary")
            fixture.expect_kept(review, f"{output}: a mount is at or below the path")
        case "mac-mount-unreadable":
            with mock.patch.object(removal_guard, "_mac_mount_points", side_effect=OSError("fixture mount failure")):
                fixture.expect_kept(review, "fixture mount failure")
        case "concurrent":
            if variant == "edit":
                expect_concurrent_edit(fixture)
            else:
                expect_replacement(fixture, checkout)
        case "interrupt":
            expect_interrupted(fixture, variant)
        case "inside-tree":
            expect_interrupted(fixture, "inside")
        case "one-absent":
            if variant == "output":
                shutil.rmtree(output)
                fixture.expect_purged(tree, fixture.checkpoint())
            elif variant == "checkout":
                shutil.rmtree(checkout)
                fixture.expect_purged(tree, fixture.checkpoint())
            else:
                expect_interrupted(fixture, "replaced")
        case "both-absent":
            shutil.rmtree(checkout)
            shutil.rmtree(output)
            fixture.expect_purged(tree, fixture.checkpoint())
            fixture.expect_purged(tree, fixture.checkpoint())
        case "claim-locks":
            expect_orphan_lock_cleanup(fixture)
        case _:
            raise AssertionError(case)


def expect_orphan_lock_cleanup(fixture: Fixture) -> None:
    root = build_folders.build_root()
    unit = fixture.tree.output.parent
    free, held, returned = (unit / name for name in ("free", "held", "returned"))
    for output in (free, held, returned):
        with build_folders.build_folder_claim_lock(output, root, exclusive=True):
            pass
    returned.mkdir()
    directory = root / ".build-claim-locks" / unit.relative_to(root)
    held_lock = directory / "held.lock"
    with process_using(held_lock, "lock"):
        keep = fixture.keep_paths(fixture.tree) + (held_lock, directory / "returned.lock", returned)
        before = tuple(map(contents, keep))
        local = refs(fixture.main)
        removed = purge.remove_orphan_claim_locks(root)
        assert removed == (directory / "free.lock",), removed
        assert not removed[0].exists()
        assert tuple(map(contents, keep)) == before
        assert refs(fixture.main) == local
        fixture.verify_survivors()


def expect_incomplete_process_scan(fixture: Fixture) -> None:
    failure = "open file scan is incomplete"
    scan = cleanup_old_folders.CleanupProcessReview(path_failure=removal_guard.Kept(failure))
    with mock.patch.object(cleanup_old_folders, "process_uses", return_value=scan):
        fixture.expect_kept(purge.WorktreeInUse, failure)


@contextmanager
def at_final_check(action: Callable[[], None], *, after_journal: bool = False) -> Generator[None]:
    remove = cleanup_old_folders.remove_reviewed_entries

    def checked_remove(checked: removal_guard.CheckedCleanupPath, approval: removal_guard.ApprovedCleanup,
                       *additional: removal_guard.CleanupTarget,
                       before_delete: Callable[[], None] | None = None) -> None:
        assert before_delete is not None
        finalize = before_delete

        def inject() -> None:
            if after_journal:
                finalize()
                action()
            else:
                action()
                finalize()

        remove(checked, approval, *additional, before_delete=inject)

    with mock.patch.object(cleanup_old_folders, "remove_reviewed_entries", checked_remove):
        yield


class GuardRemove(Protocol):
    def __call__(self, checked: removal_guard.CheckedCleanupPath,
                 approval: removal_guard.ApprovedCleanup,
                 account: Callable[[str, os.stat_result], None] | None, *,
                 mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None: ...


@contextmanager
def at_tree_check(path: Path, phase: removal_guard.RemovalPass, action: Callable[[], None]) -> Generator[None]:
    remove = cast(GuardRemove, getattr(removal_guard, "_remove"))

    def checked_remove(checked: removal_guard.CheckedCleanupPath, approval: removal_guard.ApprovedCleanup,
                       account: Callable[[str, os.stat_result], None] | None, *,
                       mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None:
        if checked.path == path and mode is phase:
            action()
        remove(checked, approval, account, mode=mode)

    with mock.patch.object(removal_guard, "_remove", checked_remove):
        yield


def expect_race(fixture: Fixture, scope: AbstractContextManager[None], before: list[tuple[Contents, ...]],
                wanted: str, paths: tuple[Path, ...]) -> None:
    tree = fixture.tree
    local_refs = refs(fixture.main)
    sidecars = tuple(base.with_suffix(".lock") for base in (tree.checkout, tree.output))
    sidecar_contents = tuple(map(contents, sidecars))
    with scope:
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint())
    assert isinstance(result, purge.WorktreeNeedsReview), result
    assert result.reasons == (wanted,), result
    assert len(before) == 1, "the guard did not reach the fixture action once"
    for path, prior in zip(paths, before[0], strict=True):
        assert contents(path) == prior, f"purge changed {path}"
    assert tuple(map(contents, sidecars)) == sidecar_contents
    assert refs(fixture.main) == local_refs
    fixture.verify_survivors()


def expect_concurrent_edit(fixture: Fixture) -> None:
    tree = fixture.tree
    paths = (tree.checkout, tree.output, tree.entry, tree.claim, tree.record_path, *fixture.sentinels)
    before: list[tuple[Contents, ...]] = []

    def add_edit() -> None:
        canary(fixture.tree.checkout / "tracked.txt")
        before.append(tuple(map(contents, paths)))

    expect_race(fixture, at_final_check(add_edit), before, "unstaged: tracked.txt", paths)


def expect_replacement(fixture: Fixture, path: Path) -> None:
    tree = fixture.tree
    saved = path.with_name(f"{path.name}-saved")
    paths = (tree.checkout, tree.output, tree.entry, tree.claim, tree.record_path, *fixture.sentinels, saved)
    before: list[tuple[Contents, ...]] = []

    def replace_path() -> None:
        _ = path.rename(saved)
        canary(path / "replacement")
        before.append(tuple(map(contents, paths)))

    scope = at_tree_check(path, removal_guard.RemovalPass.CHECK, replace_path)
    expect_race(fixture, scope, before, f"entry changed before removal: {path.name}", paths)


@contextmanager
def stop_inside_checkout(checkout: Path, stop: Callable[[], None]) -> Generator[None]:
    unlink = os.unlink
    checkout_status = checkout.stat()

    def unlink_entry(name: str, *, dir_fd: int | None = None) -> None:
        if name == "target" and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), checkout_status):
            stop()
        unlink(name, dir_fd=dir_fd)

    with mock.patch.object(os, "unlink", unlink_entry):
        yield


def expect_interrupted(fixture: Fixture, variant: str) -> None:
    tree = fixture.tree
    checkpoint = fixture.checkpoint()
    paths = (tree.checkout, tree.output, tree.entry)
    local_refs = refs(fixture.main)
    before = tuple(map(contents, fixture.keep_paths(tree)))
    stopped = "fixture interrupted removal"

    def stop() -> None:
        raise InterruptedError(stopped)

    if variant == "before":
        scope = at_final_check(stop, after_journal=True)
        kept, removed = paths, ()
    elif variant == "inside":
        scope = stop_inside_checkout(tree.checkout, stop)
        kept, removed = paths, (tree.checkout / "landed.txt",)
    else:
        scope = at_tree_check(tree.output, removal_guard.RemovalPass.DELETE, stop)
        kept = paths[1:]
        removed = (*(tree.checkout / name for name in ("landed.txt", "target", "tracked.txt", ".git")), tree.checkout)
    with scope:
        result = purge.purge_finished_worktree(tree.record, checkpoint)
    assert result == purge.WorktreePurgePending(kept, (stopped,), removed), result
    pending = tree.record_path.parent.parent / "purges" / tree.record_path.name
    assert pending.is_file(), pending
    assert tree.record_path.is_file(), tree.record_path
    assert refs(fixture.main) == local_refs
    fixture.verify_survivors()
    if variant == "before":
        assert tuple(map(contents, fixture.keep_paths(tree))) == before
    if variant == "inside":
        for path in removed:
            assert not path.exists(), path
        canary(tree.checkout / "new-work")
        fixture.expect_kept(purge.WorktreePurgePending,
                            f"{tree.checkout}: the tree changed after the pending purge was saved",
                            "unstaged: landed.txt", "untracked: new-work")
        assert pending.is_file()
        return
    if variant == "replaced":
        saved = tree.output.with_name("saved-output")
        _ = tree.output.rename(saved)
        canary(tree.output / "replacement")
        fixture.expect_kept(purge.WorktreePurgePending,
                            f"{tree.output}: the tree changed after the pending purge was saved")
        assert (saved / "payload").read_bytes() == PAYLOAD
        assert pending.is_file()
        return
    fixture.expect_purged(tree, checkpoint)
    fixture.expect_purged(tree, checkpoint)


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires bubblewrap on Linux or sandbox-exec on macOS")
class PurgeWorktreeSandboxTests(unittest.TestCase):
    sandbox: ClassVar[RemovalSandbox]
    source: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="worktree-purge-"))).resolve()
        program = shutil.which("git")
        assert program is not None, "the worktree purge proof requires Git"
        cls.sandbox = RemovalSandbox(root / "fixture", git_program=Path(program).resolve(), open_fixture_parent=True)
        cls.sandbox.configure()
        cls.source = cls.sandbox.checkout if sys.platform == "darwin" else LINUX_CHECKOUT
        if sys.platform == "darwin":
            for program in ("lsof", "ps"):
                (cls.sandbox.fixture / "bin" / program).unlink()
        cls.check_child(cls.sandbox.python("-c", PROBE_OUTSIDE, str(cls.sandbox.outside)))
        cls.check_child(cls.sandbox.python("-c", SEED, str(cls.source)))

    @staticmethod
    def check_child(result: subprocess.CompletedProcess[str]) -> None:
        if result.returncode != 0:
            raise AssertionError(
                f"sandbox exited with {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    def prove(self, case: str, *variants: str, sandbox: RemovalSandbox | None = None) -> None:
        active = self.sandbox if sandbox is None else sandbox
        before = self.sandbox.outside.read_bytes()
        self.check_child(active.python("-c", PROVE, str(self.source), case, *variants))
        self.assertEqual(self.sandbox.outside.read_bytes(), before)

    def test_purges_clean_landed_worktree(self) -> None:
        self.prove("landed")

    def test_purges_clean_retired_unit_primary_and_extra_worktrees(self) -> None:
        self.prove("retired")

    def test_keeps_staged_edits(self) -> None:
        self.prove("staged")

    def test_keeps_unstaged_edits(self) -> None:
        self.prove("unstaged")

    def test_keeps_untracked_and_ignored_files(self) -> None:
        self.prove("untracked")

    def test_keeps_commits_on_no_remote(self) -> None:
        self.prove("unpushed")

    def test_keeps_commit_on_remote_branch_outside_main(self) -> None:
        self.prove("remote-only")

    def test_keeps_worktree_after_unrelated_checkpoint(self) -> None:
        self.prove("different-checkpoint")

    def test_keeps_merge_commit_with_landed_parents(self) -> None:
        self.prove("unpublished-merge")

    def test_keeps_stash_rebase_lock_and_detached_head(self) -> None:
        self.prove("git-state", "stash", "rebase", "lock", "detached")

    def test_keeps_checkout_with_staff_current_directory_or_open_file(self) -> None:
        self.prove("checkout-in-use", "staff", "cwd", "file")

    def test_keeps_output_with_live_lease_held_child_lock_or_incomplete_scan(self) -> None:
        if sys.platform != "darwin":
            self.prove("output-in-use", "lease", "child", "scan")
            return
        # Read the real PID start outside sandbox-exec because it blocks /bin/ps.
        holder = self.sandbox.host_path(self.sandbox.temporary / "lease-holder")
        witness = self.sandbox.host_path(self.sandbox.home / "lease-witness")
        canary(holder)
        with process_using(holder, "file") as pid:
            owner = process_start.process_start(pid)
            assert isinstance(owner, process_start.Started), owner
            _ = witness.write_text(f"{pid}\n{owner.start}\n")
            try:
                self.prove("output-in-use", "lease", "child", "scan")
                self.assertEqual(process_start.process_start(pid), owner)
            finally:
                witness.unlink()

    def test_refuses_main_protected_and_mismatched_checkout(self) -> None:
        self.prove("wrong-checkout", "main", "protected", "registration")

    def test_refuses_unassigned_replaced_and_misdirected_output(self) -> None:
        self.prove("wrong-output", "unassigned", "replace", "link")

    def test_refuses_linked_parent_path_alias_and_mounts(self) -> None:
        self.prove("unsafe-path", "parent", "alias", "symlink")
        for variant in ("output", "child"):
            with self.subTest(mount=variant):
                output = self.sandbox.build / REPO / UNIT / f"mount-{variant}"
                mount = output if variant == "output" else output / "mounted"
                if sys.platform == "darwin":
                    self.prove_mac_mount(mount, variant)
                else:
                    self.sandbox.bind_source.mkdir(exist_ok=True)
                    self.prove("mount", variant, sandbox=replace(self.sandbox, bind_target=mount))

    def prove_mac_mount(self, mount: Path, variant: str) -> None:
        device = ToolFolderMountRemovalTests("test_does_not_follow_a_bind_mount_inside_the_leftover")
        local = self.sandbox.host_path(mount)
        local.mkdir(parents=True)
        image = self.sandbox.fixture / f"purge-{variant}.dmg"
        _ = device.disk_image("create", "-size", "16m", "-fs", "HFS+", "-layout", "NONE",
                              "-type", "UDIF", str(image))
        with device.attach_image(image, local):
            self.prove("mount", variant)

    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS mount table")
    def test_keeps_both_paths_when_mac_mount_table_is_unreadable(self) -> None:
        self.prove("mac-mount-unreadable")

    def test_keeps_concurrent_edit_and_checkout_replacement(self) -> None:
        self.prove("concurrent", "edit", "replace")

    def test_resumes_after_stop_before_removal_and_between_paths(self) -> None:
        self.prove("interrupt", "before", "between")

    def test_keeps_new_work_after_interruption_inside_tree(self) -> None:
        self.prove("inside-tree")

    def test_reconciles_one_absent_path_and_keeps_replacement(self) -> None:
        self.prove("one-absent", "output", "checkout", "replaced")

    def test_reconciles_both_absent_paths_idempotently(self) -> None:
        self.prove("both-absent")

    def test_removes_only_free_orphan_claim_locks(self) -> None:
        self.prove("claim-locks")
