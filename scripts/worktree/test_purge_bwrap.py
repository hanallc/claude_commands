"""Prove worktree purge against private Git repositories and build folders."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stdout
from dataclasses import dataclass, replace
import fcntl
import io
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
from scripts.lib import build_folders, git_files, process_start, removal_guard, session_move
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lib.test_build_folders_bwrap_mounts import ToolFolderMountRemovalTests
from scripts.lint import tmp_sweep
from scripts.lint.test_removal_bwrap import PROBE_OUTSIDE
from scripts.message import process_table, session_send
from scripts.production import production_doc, staff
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


def journal_lines(journal: Path) -> tuple[object, ...]:
    return tuple(cast(object, json.loads(line)) for line in journal.read_text().splitlines())


def purge_journals(tree: Tree) -> tuple[Path, ...]:
    root = tree.record_path.parent.parent / "purges"
    found: list[Path] = []
    for candidate in sorted(root.glob("*-*.json")):
        header, *_events = journal_lines(candidate)
        if isinstance(header, dict) and cast(dict[str, object], header).get("original") == str(tree.checkout):
            found.append(candidate)
    return tuple(found)


def purge_journal(tree: Tree) -> Path:
    journal, = purge_journals(tree)
    return journal


def refs(repo: Path) -> str:
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def allocate_purge_output(checkout: Path, output: Path) -> None:
    if hasattr(worktrees, "_ensure_target_link_with_purge"):
        allocate = cast(Callable[[Path, Path], None], getattr(worktrees, "_ensure_target_link_with_purge"))
        allocate(checkout, output)
    else:
        allocate_original = cast(Callable[..., None], worktrees.ensure_target_link)
        allocate_original(checkout, output, record_assignment=True)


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

    def make_tree(self, short: str, *, unit: str = UNIT, start: str = "refs/remotes/origin/main",
                  allocate: bool = True) -> Tree:
        branch = f"{unit}/{short}"
        checkout = build_folders.worktree_path(REPO, unit, short)
        output = build_folders.output_path(REPO, unit, short)
        checkout.parent.mkdir(parents=True, exist_ok=True)
        _ = git(self.main, "worktree", "add", "-b", branch, str(checkout), start)
        if allocate:
            allocate_purge_output(checkout, output)
            canary(output / "payload")
        else:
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

    def land_checkout(self) -> None:
        self.tip = git(self.tree.checkout, "rev-parse", "HEAD")
        _ = git(self.tree.checkout, "push", "origin", "HEAD:main")
        self.origin_refs = refs(origin())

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
        result = purge.purge_finished_worktree(tree.record, reason, purge.PurgeMode.REMOVE)
        assert result == purge.PurgedWorktree(tree.checkout, tree.output, tree.entry), result
        self.verify_removed(tree)
        assert refs(self.main) == before, "purge changed the local refs"

    def expect_kept(self, result_type: type[object], *reasons: str,
                    tree: Tree | None = None, record: worktree_records.WorktreeRecord | None = None,
                    reason: purge.PublishedCheckpoint | purge.UnitRetirement | None = None,
                    mode: purge.PurgeMode = purge.PurgeMode.REMOVE) -> None:
        tree = self.tree if tree is None else tree
        paths = self.keep_paths(tree)
        before = tuple(map(contents, paths))
        local_refs = refs(self.main)
        registrations = git(self.main, "worktree", "list", "--porcelain", "-z")
        result = purge.purge_finished_worktree(record or tree.record, reason or self.checkpoint(), mode)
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
def process_using(path: Path, mode: Literal["cwd", "file", "lock", "mapping"]) -> Generator[int]:
    program = (
        "import fcntl, mmap, os, sys\n"
        "if sys.argv[2] == 'cwd':\n"
        "    os.chdir(sys.argv[1])\n"
        "else:\n"
        "    opened = open(sys.argv[1], 'rb')\n"
        "    if sys.argv[2] == 'lock':\n"
        "        fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    if sys.argv[2] == 'mapping':\n"
        "        mapping = mmap.mmap(opened.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False)\n"
        "        opened.close()\n"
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
            expect_checkout_hold(fixture)
        case "hold-process":
            expect_process_keeps_hold(fixture, variant)
        case "hold-ctime":
            expect_changed_hold(fixture)
        case "hold-interrupt":
            expect_interrupted_hold_rename(fixture)
        case "hold-scan":
            expect_hold_scan(fixture, variant)
        case "hold-fingerprint":
            expect_hold_fingerprint(fixture)
        case "hold-attribute":
            expect_changed_hold_attribute(fixture)
        case "unreadable-attributes":
            expect_unreadable_attributes(fixture)
        case "torn-hold-tail":
            expect_torn_hold_tail(fixture)
        case "hold-pending":
            expect_scan_while_registration_pending(fixture)
        case "hold-restore":
            expect_restored_capture(fixture, collision=variant == "collision")
        case "hold-reused":
            expect_reused_checkout_path(fixture)
        case "wrong-registration-plan":
            expect_hold_with_wrong_registration(fixture)
        case "move-without-record":
            expect_header_without_move_record(fixture)
        case "version-three":
            expect_version_three_hold(fixture)
        case "allocation-collision":
            expect_allocation_collision(fixture, variant)
        case "fresh-origin":
            _ = git(fixture.main, "update-ref", "refs/remotes/origin/main", fixture.base)
            assert git(origin(), "rev-parse", "main") == fixture.tip != fixture.base
            _ = git(fixture.main, "merge-base", "--is-ancestor", fixture.tip, "origin/main", status=1)
            fixture.expect_purged(tree, fixture.checkpoint())
        case "submodule":
            _ = git(checkout, "update-index", "--add", "--cacheinfo", f"160000,{fixture.base},module")
            _ = git(checkout, "commit", "-m", "Record submodule")
            fixture.land_checkout()
            canary(checkout / "module/local")
            fixture.expect_kept(review, "submodule has unverified entries: module")
        case "detached-reflog":
            _ = git(checkout, "switch", "--detach")
            _ = git(checkout, "commit", "--allow-empty", "-m", "Keep detached work")
            tip = git(checkout, "rev-parse", "HEAD")
            _ = git(checkout, "switch", tree.record.branch)
            assert not git(fixture.main, "for-each-ref", "--contains", tip)
            fixture.expect_kept(review, f"commit not on origin/main: {tip}")
        case "worktree-registration":
            expect_registration_entry(fixture, variant)
        case "permitted-registration":
            other_tip = git(origin(), "rev-parse", "refs/heads/other")
            _ = git(checkout, "fetch", "origin", "other")
            _ = git(checkout, "update-ref", "ORIG_HEAD", fixture.tip)
            assert other_tip in (tree.entry / "FETCH_HEAD").read_text()
            fixture.expect_purged(tree, fixture.checkpoint())
        case "old-head-reflog":
            log = tree.entry / "logs/HEAD"
            commit = git(checkout, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Old reflog commit")
            with log.open("a") as stream:
                _ = stream.write(f"{commit} {fixture.tip} Proof <proof@example.test> 1795971600 +0000\tSwitch\n")
            assert commit not in git(checkout, "reflog", "show", "--format=%H", "HEAD").splitlines()
            fixture.expect_kept(review, f"commit not on origin/main: {commit}")
        case "output-identity":
            expect_unproved_output(fixture, variant)
        case "allocation-stop":
            expect_uncertain_output(fixture, variant)
        case "claim-mount":
            mount = tree.claim.parents[2]
            assert mount in removal_guard.platform_mount_points()
            canary(mount / "payload")
            fixture.expect_kept(review, f"{tree.claim}: a mount is between the build root and the claim file")
            assert (mount / "payload").read_bytes() == PAYLOAD
        case "late-file":
            expect_late_file_replacement(fixture)
        case "late-output":
            expect_late_output_replacement(fixture)
        case "late-registration-head":
            expect_registration_head_change_before_hold(fixture)
        case "staff-held":
            expect_staff_lock(fixture, report=variant == "report")
        case "late-staff":
            expect_staff_assignment_excluded(fixture)
        case "replay-claim":
            expect_replay_claim(fixture, variant)
        case "replay-progress":
            expect_replay_progress(fixture, variant)
        case "report-locks":
            expect_report_without_lock_files(fixture)
        case "staff-write":
            expect_staff_write_during_scan(fixture)
        case "late-lease":
            expect_report_checks_lease_after_fetch(fixture)
        case "orphan-pending":
            expect_pending_record_blocks_orphan_cleanup(fixture)
        case "orphan-malformed":
            expect_malformed_pending_stops_orphan_cleanup(fixture)
        case "retired":
            primary = fixture.make_tree("worktree")
            other = fixture.make_tree("other-unit", unit="other")
            numbered = output.with_name("1")
            canary(numbered / "payload")
            untouched = (*fixture.keep_paths(other), numbered)
            before = tuple(map(contents, untouched))
            active = {"machine": remote.local_machine(), "path": str(primary.checkout), "state": "present"}
            # The fixture has no native workers. Mac sandbox-exec blocks ps.
            workers = mock.patch.object(process_table, "snapshot", return_value={}) if sys.platform == "darwin" else nullcontext()
            with fixture.staff_path(UNIT, worktree=active), workers:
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
            _ = git(checkout, "commit", "--allow-empty", "-m", "Unpublished work")
            tip = git(checkout, "rev-parse", "HEAD")
            reason = purge.PublishedCheckpoint("production", fixture.base)
            fixture.expect_kept(review, f"commit not on origin/main: {tip}",
                                "the published checkpoint does not contain the worktree on the destination branch",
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


def held_checkout(fixture: Fixture, tree: Tree | None = None) -> Path:
    tree = fixture.tree if tree is None else tree
    before = contents(tree.checkout)
    branches = refs(fixture.main)
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.PurgedWorktree) and result.hold is not None, result
    hold = result.hold
    fixture.verify_removed(tree)
    assert contents(hold) == before and refs(fixture.main) == branches, result
    assert hold.parent.parent == tree.checkout.parent
    assert hold.parent.stat().st_mode & 0o777 == 0o700 and hold.parent.stat().st_uid == os.geteuid()
    return hold


def sweep_holds(mode: purge.PurgeMode = purge.PurgeMode.REMOVE) -> str:
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        result = purge.end_finished_worktrees(purge.Nightly(), policy=mode)
    assert result.mode is mode, result
    return stdout.getvalue()


@contextmanager
def capture_hold_notice() -> Generator[list[tuple[str, ...]]]:
    notices: list[tuple[str, ...]] = []
    keys: set[str] = set()

    def send(*arguments: str) -> list[str]:
        assert "--once-per-key" in arguments, arguments
        key = arguments[arguments.index("--key") + 1]
        if key not in keys:
            notices.append(arguments)
            keys.add(key)
        return [sys.executable, "-B", "-c", "pass"]

    with mock.patch.object(session_send, "send_argv", send):
        yield notices


def expect_checkout_hold(fixture: Fixture) -> None:
    tree = fixture.tree
    hold = held_checkout(fixture)
    journal = purge_journal(tree)
    moved = journal_lines(journal)
    assert any(isinstance(event, list) and cast(list[object], event)[0] == "moved" for event in moved), moved
    assert "registration removed" in moved and "done" in moved
    before = contents(hold)
    _ = sweep_holds(purge.PurgeMode.REPORT)
    assert contents(hold) == before and journal_lines(journal) == moved
    report = sweep_holds()
    assert "Removed the held checkout" in report, report
    assert not hold.parent.exists()
    assert journal_lines(journal) == (*moved, "hold removed")
    fixture.verify_survivors()


def expect_hold_with_wrong_registration(fixture: Fixture) -> None:
    tree = fixture.tree
    backup = fixture.root / "saved-registration"
    _ = shutil.copytree(tree.entry, backup)
    hold = held_checkout(fixture)
    _ = backup.rename(tree.entry)
    journal = purge_journal(tree)
    wrong = tree.entry.with_name("absent-registration")
    events: list[object] = []
    for event in journal_lines(journal):
        value = cast(list[object], event) if isinstance(event, list) else event
        match value:
            case {"version": 5}:
                header = cast(dict[str, object], event).copy()
                _ = header.pop("registration", None)
                events.append(header)
            case ["plan", dict()]:
                fields = cast(dict[str, object], cast(list[object], value)[1])
                events.append(["plan", {**fields, "registration": str(wrong)}])
            case ["capture", str(original), str(capture)] if Path(original).is_relative_to(tree.entry):
                path = wrong / Path(original).relative_to(tree.entry)
                captured = Path(capture)
                if captured.is_relative_to(tree.entry):
                    captured = wrong / captured.relative_to(tree.entry)
                events.append(["capture", str(path), str(captured.with_name(path.name))])
            case ["removed", str(original)] if Path(original).is_relative_to(tree.entry):
                events.append(["removed", str(wrong / Path(original).relative_to(tree.entry))])
            case _:
                events.append(cast(object, event))
    damaged = "".join(json.dumps(event) + "\n" for event in events)
    _ = journal.write_text(damaged)
    before = contents(hold)
    report = sweep_holds()
    assert hold.is_dir() and contents(hold) == before, report
    assert "the held checkout names another Git registration" in report, report
    assert tree.entry.is_dir() and journal.read_text() == damaged, report


def expect_header_without_move_record(fixture: Fixture) -> None:
    tree = fixture.tree
    key = "1" * 64
    ticket = key[:32]
    identity = removal_guard.identity(tree.checkout.lstat())
    record = worktree_records.record_with_generation(tree.record, key, identity)
    worktrees.write_record(record)
    folder = worktree_records.state_folder().parent / "purges"
    folder.mkdir()
    journal = folder / f"{key}-{ticket}.json"
    header = {"version": 5, "record": key, "ticket": ticket, "original": str(tree.checkout.with_name("absent")),
              "branch": record.branch, "repo": record.repo, "identity": identity}
    saved = json.dumps(header) + "\n"
    _ = journal.write_text(saved)
    with fixture.staff_path("unit"):
        result = purge.purge_finished_worktree(record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    assert tree.checkout.is_dir() and tree.output.is_dir() and tree.entry.is_dir(), result
    assert journal.read_text() == saved, result


def expect_version_three_hold(fixture: Fixture) -> None:
    hold = held_checkout(fixture)
    journal = purge_journal(fixture.tree)
    header, plan, *events = journal_lines(journal)
    saved = cast(dict[str, object], header)
    fields = cast(dict[str, object], cast(list[object], plan)[1])
    old_events: list[object] = []
    for event in events:
        match event:
            case ["capture", str(original), str(capture)]:
                old_events.append([original, capture])
            case ["removed", str(original)]:
                old_events.append([original, None])
            case _:
                old_events.append(event)
    _ = journal.write_text("".join(json.dumps(event) + "\n" for event in (
        {**saved, **fields, "version": 3}, *old_events)))
    report = sweep_holds()
    assert "Removed the held checkout" in report and not hold.exists(), report
    assert journal_lines(journal)[-1] == "hold removed"


def expect_process_keeps_hold(fixture: Fixture, variant: str) -> None:
    hold = held_checkout(fixture)
    target = hold if variant in ("cwd", "root") else hold / "tracked.txt"
    action = {"cwd": tmp_sweep.WORKS_IN, "root": tmp_sweep.ROOTS_IN,
              "file": tmp_sweep.HOLDS_FILE, "mapping": tmp_sweep.MAPS_FILE}[variant]
    with ExitStack() as active:
        if variant == "root":
            # Supply the process root that the fixture cannot create.
            pid = 1234
            uses = cleanup_old_folders.CleanupProcessReview(paths=((str(target), pid, action),))
            _ = active.enter_context(mock.patch.object(cleanup_old_folders, "process_uses", return_value=uses))
        else:
            assert variant in ("cwd", "file", "mapping")
            pid = active.enter_context(process_using(target, variant))
        notices = active.enter_context(capture_hold_notice())
        before = contents(hold)
        report = sweep_holds()
        assert f"pid {pid} {action}" in report, report
        assert len(notices) == 1 and contents(hold) == before
    report = sweep_holds()
    assert not hold.parent.exists(), report


def expect_changed_hold(fixture: Fixture) -> None:
    hold = held_checkout(fixture)
    changed = hold / "tracked.txt"
    changed.chmod(0o700)
    before = contents(hold)
    with capture_hold_notice() as notices:
        report = sweep_holds()
        _ = sweep_holds()
    assert "changed after the hold rename" in report and contents(hold) == before, report
    assert len(notices) == 1, notices
    notice = notices[0]
    assert notice[notice.index("--to") + 1] == "bob", notice
    message = notice[notice.index("--text") + 1]
    assert f"{hold} (branch {fixture.tree.record.branch}, 0 commits not on origin/main)" in message, notice
    assert str(changed) in message, notice
    fixture.verify_survivors()


def expect_interrupted_hold_rename(fixture: Fixture) -> None:
    tree = fixture.tree
    rename = session_move.rename_exclusive
    before = contents(tree.checkout)

    def rename_then_stop(source_parent: int, source: str, target_parent: int, target: str) -> None:
        rename(source_parent, source, target_parent, target)
        if source == tree.checkout.name:
            raise InterruptedError("fixture stopped after checkout rename")

    with mock.patch.object(session_move, "rename_exclusive", rename_then_stop):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    moved, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
    assert contents(moved) == before and not tree.checkout.exists() and not tree.output.exists()
    journal = purge_journal(tree)
    original = journal_lines(journal)
    with capture_hold_notice() as notices:
        report = sweep_holds()
        _ = sweep_holds()
    assert "checkout rename time is unavailable" in report, report
    assert contents(moved) == before and journal_lines(journal) == original
    assert len(notices) == 1, notices


def expect_changed_hold_attribute(fixture: Fixture) -> None:
    tree = fixture.tree
    rename = session_move.rename_exclusive
    written: list[Path] = []

    def rename_then_write(source_parent: int, source: str, target_parent: int, target: str) -> None:
        rename(source_parent, source, target_parent, target)
        if source != tree.checkout.name:
            return
        hold, = tree.checkout.parent.glob(f".removal-*/{source}")
        if sys.platform == "darwin":
            _ = subprocess.run(["/usr/bin/xattr", "-w", "user.purge-proof", "changed", str(hold)],
                               check=True, capture_output=True, timeout=15)
        else:
            os.setxattr(hold, "user.purge-proof", b"changed")
        written.append(hold)

    with mock.patch.object(session_move, "rename_exclusive", rename_then_write):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    hold, = written
    assert isinstance(result, purge.PurgedWorktree) and result.hold == hold, result
    before = contents(hold)
    with capture_hold_notice() as notices:
        report = sweep_holds()
        _ = sweep_holds()
    assert hold.is_dir() and contents(hold) == before, report
    assert "entries changed around the checkout rename" in report and len(notices) == 1, (report, notices)
    if sys.platform == "darwin":
        value = subprocess.run(["/usr/bin/xattr", "-p", "user.purge-proof", str(hold)], check=True,
                               capture_output=True, timeout=15).stdout.strip()
    else:
        value = os.getxattr(hold, "user.purge-proof")
    assert value == b"changed", value
    fixture.verify_survivors()


def expect_unreadable_attributes(fixture: Fixture) -> None:
    tree = fixture.tree
    reader = "_mac_attributes" if sys.platform == "darwin" else "_extended_attributes"
    with mock.patch.object(cleanup_old_folders, reader, create=True,
                           side_effect=PermissionError("fixture cannot read attributes")) as read:
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert not purge.removed_checkout(result, tree.checkout), result
    fixture.verify_survivors()
    assert all(path.exists() for path in (tree.checkout, tree.output, tree.entry)), result
    assert "fixture cannot read attributes" in str(result), result
    read.assert_called()


def expect_torn_hold_tail(fixture: Fixture) -> None:
    hold = held_checkout(fixture)
    journal = purge_journal(fixture.tree)
    before = journal.read_bytes() + b'["moved",'
    _ = journal.write_bytes(before)
    files = contents(hold)
    with capture_hold_notice() as notices:
        report = sweep_holds()
        _ = sweep_holds()
    heading = f"{hold} (branch {fixture.tree.record.branch}, 0 commits not on origin/main)"
    assert heading in report and "Kept the checkout" in report, report
    assert hold.is_dir() and contents(hold) == files and journal.read_bytes() == before
    assert len(notices) == 1 and "bob" in notices[0], notices
    assert heading in notices[0][notices[0].index("--text") + 1], notices
    fixture.verify_survivors()


def expect_hold_scan(fixture: Fixture, variant: str) -> None:
    hold = held_checkout(fixture)
    checked: list[tuple[Path, ...]] = []

    def evidence(paths: Sequence[Path], *, check_links: bool = False,
                 ignored_fds: frozenset[int] = tmp_sweep.NO_IGNORED_FDS,
                 gate_root: Path | cleanup_old_folders.GateRootNotSelected = cleanup_old_folders.GateRootNotSelected.NOT_SELECTED,
                 ) -> cleanup_old_folders.CleanupProcessReview:
        assert ignored_fds and gate_root is cleanup_old_folders.GateRootNotSelected.NOT_SELECTED
        assert not check_links, "the strict path scan must not require separate PWD evidence"
        checked.append(tuple(paths))
        missing = removal_guard.Kept("fixture path scan incomplete")
        path_failure = missing if variant == "incomplete" else cleanup_old_folders.NoUseFound.CLEAR
        return cleanup_old_folders.CleanupProcessReview(path_failure=path_failure, pwd_failure=missing)

    with capture_hold_notice() as notices, mock.patch.object(cleanup_old_folders, "process_uses", evidence):
        report = sweep_holds()
    assert checked == [(hold.parent,)], checked
    if variant == "incomplete":
        assert hold.is_dir() and "fixture path scan incomplete" in report and len(notices) == 1, report
    else:
        assert not hold.parent.exists() and not notices, report


def expect_hold_fingerprint(fixture: Fixture) -> None:
    hold = held_checkout(fixture)
    name = "inspect_purge_tree" if hasattr(cleanup_old_folders, "inspect_purge_tree") else "inspect_cleanup_tree"
    inspect = cast(Callable[..., cleanup_old_folders.CleanupTree], getattr(cleanup_old_folders, name))
    traversals: list[int | None] = []

    def inspect_once(checked: cleanup_old_folders.CheckedCleanup,
                     entries: dict[Path, cleanup_old_folders.CleanupEntry] | cleanup_old_folders.Snapshot =
                     cleanup_old_folders.Snapshot.PREVIEW, *,
                     mode: cleanup_old_folders.CleanupMode = cleanup_old_folders.CleanupMode.STANDARD,
                     root_ctime: int | None = None, verify_attributes: bool = False) -> cleanup_old_folders.CleanupTree:
        if checked.path == hold:
            traversals.append(root_ctime)
        return inspect(checked, entries, mode=mode, root_ctime=root_ctime, verify_attributes=verify_attributes)

    with mock.patch.object(cleanup_old_folders, name, inspect_once):
        report = sweep_holds()
    assert len(traversals) == 1 and traversals[0] is not None and not hold.exists(), (traversals, report)


def expect_scan_while_registration_pending(fixture: Fixture) -> None:
    tree = fixture.tree

    def stop() -> None:
        raise InterruptedError("fixture stopped before removing the registration")

    with at_tree_check(tree.entry, removal_guard.RemovalPass.DELETE, stop):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    hold, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
    journal = purge_journal(tree)
    before = journal_lines(journal)
    assert tree.entry.is_dir() and "registration removed" not in before
    with capture_hold_notice() as notices, process_using(hold / "tracked.txt", "file") as pid:
        report = sweep_holds()
        assert f"pid {pid} {tmp_sweep.HOLDS_FILE}" in report and len(notices) == 1, report
    assert hold.is_dir() and journal_lines(journal) == before
    fixture.expect_purged(tree, fixture.checkpoint())
    report = sweep_holds()
    assert not hold.exists(), report


def expect_restored_capture(fixture: Fixture, *, collision: bool) -> None:
    tree = fixture.tree
    saved = tree.checkout.with_name("saved-checkout")
    old = contents(tree.checkout)
    rename = session_move.rename_exclusive
    replaced = False

    def substitute(source_parent: int, source: str, target_parent: int, target: str) -> None:
        nonlocal replaced
        if not replaced and source == tree.checkout.name:
            replaced = True
            _ = tree.checkout.rename(saved)
            canary(tree.checkout / "replacement")
            rename(source_parent, source, target_parent, target)
            if collision:
                canary(tree.checkout / "occupant")
            return
        rename(source_parent, source, target_parent, target)

    with mock.patch.object(session_move, "rename_exclusive", substitute):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert replaced and contents(saved) == old, result
    assert isinstance(result, purge.WorktreePurgePending), result
    journal = purge_journal(tree)
    events = journal_lines(journal)
    assert not any(isinstance(event, list) and cast(list[object], event)[0] == "moved" for event in events), events
    if collision:
        hold, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
        assert hold in result.kept and str(hold) in " ".join(result.reasons), result
        assert (hold / "replacement").read_bytes() == PAYLOAD
        assert (tree.checkout / "occupant").read_bytes() == PAYLOAD
    else:
        assert "restored the entry captured" in " ".join(result.reasons), result
        assert (tree.checkout / "replacement").read_bytes() == PAYLOAD
    assert tree.entry.is_dir()


def expect_reused_checkout_path(fixture: Fixture) -> None:
    tree = fixture.tree
    first = held_checkout(fixture)
    old = purge_journal(tree)
    _ = git(fixture.main, "worktree", "add", str(tree.checkout), tree.record.branch)
    allocate_purge_output(tree.checkout, tree.output)
    canary(tree.output / "new-output")
    record = replace(tree.record, made_at="2026-11-29T18:00:00+00:00")
    worktrees.write_record(record)
    second = held_checkout(fixture, replace(tree, record=record))
    assert first.is_dir() and second.is_dir() and first != second
    assert old in purge_journals(tree) and len(purge_journals(tree)) == 2
    report = sweep_holds()
    assert not first.exists() and not second.exists(), report


def expect_allocation_collision(fixture: Fixture, variant: str) -> None:
    tree = fixture.make_tree(f"collision-{variant}", allocate=False)
    rename = session_move.rename_exclusive
    competing = "1" * 32
    leaf = ".worktree-output-token"
    stages: list[Path] = []

    def create_competitor(source_parent: int, source: str, target_parent: int, target: str) -> None:
        tree.output.mkdir()
        _ = (tree.output / leaf).write_text(competing)
        canary(tree.output / "payload")
        stage, = (candidate for candidate in tree.output.parent.glob(".output-*")
                  if os.path.samestat(candidate.stat(), os.fstat(source_parent)))
        stages.append(stage)
        if variant == "entry":
            canary(stage / source / "unexpected")
        rename(source_parent, source, target_parent, target)

    with ExitStack() as injected:
        _ = injected.enter_context(mock.patch.object(session_move, "rename_exclusive", create_competitor))
        if variant == "failure":
            _ = injected.enter_context(mock.patch.object(removal_guard, "remove_checked_entry",
                                                         side_effect=OSError("fixture cleanup failed")))
        try:
            allocate_purge_output(tree.checkout, tree.output)
        except (OSError, ValueError) as error:
            expected = {"entry": "staged allocation changed", "failure": "fixture cleanup failed"}
            assert variant in expected and expected[variant] in str(error), error
        else:
            assert variant == "competing", variant
    stage, = stages
    assert stage.exists() == (variant != "competing"), stage
    if variant == "entry":
        assert (stage / tree.output.name / "unexpected").read_bytes() == PAYLOAD
    if variant != "competing":
        assert (stage / tree.output.name / leaf).read_text().strip() != competing
    assert worktrees.assigned_output_identity(tree.checkout, tree.output) is None
    assert (tree.output / leaf).read_text() == competing
    assert (tree.output / "payload").read_bytes() == PAYLOAD
    fixture.expect_kept(purge.WorktreeNeedsReview, f"{tree.output}: cannot prove the saved output token", tree=tree)


def expect_registration_entry(fixture: Fixture, variant: str) -> None:
    tree = fixture.tree
    tip = git(tree.checkout, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Private work")
    paths = {
        "root-ref": "ORIG_HEAD", "worktree-ref": "refs/worktree/keep",
        "bisect": "refs/bisect/keep", "rewritten": "refs/rewritten/keep",
        "log": "logs/refs/worktree/keep", "unknown": "unexpected",
    }
    relative = paths[variant]
    path = tree.entry / relative
    if variant == "log":
        _ = git(tree.checkout, "update-ref", "--create-reflog", "refs/worktree/keep", tip)
        log = path.read_bytes()
        _ = git(tree.checkout, "update-ref", "-d", "refs/worktree/keep")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_bytes(log)
        assert not (tree.entry / "refs/worktree/keep").exists()
    elif variant == "unknown":
        canary(path)
    else:
        _ = git(tree.checkout, "update-ref", relative, tip)
        assert path.read_text().strip() == tip
    rejected = tree.entry / ("logs/refs" if variant == "log" else relative.split("/")[0])
    paths_before = fixture.keep_paths(tree)
    before_contents = tuple(map(contents, paths_before))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreeNeedsReview), result
    assert any(str(rejected) in reason or tip in reason for reason in result.reasons), result
    assert tuple(map(contents, paths_before)) == before_contents
    fixture.verify_survivors()


def expect_unproved_output(fixture: Fixture, variant: str) -> None:
    tree = fixture.tree
    output = tree.output
    token = output / ".worktree-output-token"
    saved = output.with_name("assigned-output")
    if variant == "missing":
        token.unlink()
    elif variant == "changed":
        _ = token.write_text("0" * 32)
    else:
        _ = output.rename(saved)
        canary(output / "replacement")
    kept = fixture.keep_paths(tree) + (saved,)
    before = tuple(map(contents, kept))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreeNeedsReview), result
    assert any(str(output) in reason and ("assignment" in reason or "token" in reason)
               for reason in result.reasons), result
    assert tuple(map(contents, kept)) == before
    fixture.verify_survivors()


def expect_uncertain_output(fixture: Fixture, variant: str) -> None:
    tree = fixture.make_tree(f"uncertain-{variant}", allocate=False)
    sync = os.fsync
    rename = session_move.rename_exclusive
    stages: list[Path] = []
    previous_stages = set(tree.output.parent.glob(".output-*"))
    interrupted = "fixture interrupted output allocation"

    def rename_with_sync_failure(source_parent: int, source: str, target_parent: int, target: str) -> None:
        fail_on = target_parent if variant == "target-sync" else source_parent

        def fail_sync(descriptor: int) -> None:
            if descriptor == fail_on:
                stages.extend(set(tree.output.parent.glob(".output-*")) - previous_stages)
                raise OSError(interrupted)
            sync(descriptor)

        with mock.patch.object(os, "fsync", fail_sync):
            rename(source_parent, source, target_parent, target)

    if variant == "save-assignment":
        seam = mock.patch.object(worktrees, "record_output_identity", side_effect=OSError(interrupted))
    else:
        seam = mock.patch.object(session_move, "rename_exclusive", rename_with_sync_failure)
    with seam:
        try:
            allocate_purge_output(tree.checkout, tree.output)
        except OSError as error:
            assert str(error) == interrupted, error
        else:
            raise AssertionError("the fixture did not interrupt the allocation")
    assert worktrees.assigned_output_identity(tree.checkout, tree.output) is None
    token = tree.output / ".worktree-output-token"
    assert len(token.read_text().strip()) == 32, token
    if variant != "save-assignment":
        assert len(stages) == 1 and stages[0].is_dir(), stages
    canary(tree.output / "payload")
    kept = fixture.keep_paths(tree) + tuple(stages)
    before = tuple(map(contents, kept))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreeNeedsReview), result
    assert any(str(tree.output) in reason and "token" in reason for reason in result.reasons), result
    assert tuple(map(contents, kept)) == before
    fixture.verify_survivors()


def expect_late_file_replacement(fixture: Fixture) -> None:
    tree = fixture.tree
    target = tree.output / "payload"
    replacement = tree.output.parent / "replacement"
    canary(replacement)
    prior = replacement.stat()
    parent = tree.output.stat()
    stat_path = os.stat
    ready = False
    inspected = 0

    def enable_swap() -> None:
        nonlocal ready
        ready = True

    def stat_then_swap(path: str | bytes | Path | int, *, dir_fd: int | None = None,
                       follow_symlinks: bool = True) -> os.stat_result:
        nonlocal inspected
        found = stat_path(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if ready and path == target.name and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), parent):
            inspected += 1
            if inspected == 2:
                os.replace(replacement, target)
        return found

    with at_final_check(enable_swap, after_journal=True), mock.patch.object(os, "stat", stat_then_swap):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert inspected >= 2 and not replacement.exists(), "the final stat seam did not replace the file"
    assert isinstance(result, purge.WorktreePurgePending), result
    assert target.read_bytes() == PAYLOAD and os.path.samestat(target.stat(), prior), result
    assert tree.checkout.is_dir() and tree.entry.is_dir(), result
    fixture.verify_survivors()


def expect_late_output_replacement(fixture: Fixture) -> None:
    tree = fixture.tree
    output = tree.output
    saved = output.with_name("previous-output")
    paths = (*fixture.keep_paths(tree), saved)
    before: list[tuple[Contents, ...]] = []

    def replace_output() -> None:
        _ = output.rename(saved)
        canary(output / "replacement")
        before.append(tuple(map(contents, paths)))

    with at_final_check(replace_output):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, (purge.WorktreeNeedsReview, purge.WorktreePurgePending)), result
    assert len(before) == 1, "the replacement seam did not run once"
    assert tuple(map(contents, paths)) == before[0]
    fixture.verify_survivors()


def expect_registration_head_change_before_hold(fixture: Fixture) -> None:
    """A HEAD change in the Git registration during output deletion stops the checkout hold."""
    tree = fixture.tree
    remove = removal_guard._remove_for_purge  # pyright: ignore[reportPrivateUsage]
    changed: list[str] = []

    def remove_then_change_head(checked: removal_guard.CheckedEntry | removal_guard.CheckedCleanupPath,
                                approval: removal_guard.ApprovedCleanup | removal_guard.ProvedCopyCleanup
                                | removal_guard.BuildRemoval,
                                account: Callable[[str, os.stat_result], None] | None, *,
                                mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None:
        remove(checked, approval, account, mode=mode)
        if mode is removal_guard.RemovalPass.DELETE and checked.path == tree.output:
            _ = git(tree.checkout, "update-ref", "--no-deref", "HEAD", fixture.base)
            changed.append(git(tree.checkout, "rev-parse", "HEAD"))

    with mock.patch.object(removal_guard, "_remove_for_purge", remove_then_change_head):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert changed == [fixture.base], "the HEAD change seam did not run once"
    assert not isinstance(result, purge.PurgedWorktree), result
    assert tree.checkout.is_dir() and not tree.output.exists(), result
    assert not tuple(tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")), result
    assert git(tree.checkout, "rev-parse", "HEAD") == fixture.base


def expect_staff_lock(fixture: Fixture, *, report: bool) -> None:
    tree = fixture.tree
    lock = staff.record_path().with_name(f"{staff.record_path().name}.lock")
    lock.touch()
    mode = purge.PurgeMode.REPORT if report else purge.PurgeMode.REMOVE
    with lock.open("r+") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fixture.expect_kept(purge.WorktreeInUse, f"staff lock held: {lock}", mode=mode)
        if not report:
            location = {"machine": remote.local_machine(), "path": str(tree.checkout), "state": "present"}
            with fixture.staff_path(UNIT, worktree=location):
                fcntl.flock(writer, fcntl.LOCK_UN)
                fixture.expect_kept(purge.WorktreeInUse, f"staff row {UNIT} holds {tree.checkout}")


def expect_staff_assignment_excluded(fixture: Fixture) -> None:
    tree = fixture.tree
    record = staff.record_path()
    lock = record.with_name(f"{record.name}.lock")
    lock.touch()
    initial = record.read_bytes()
    attempts = 0
    with ExitStack() as assignments:
        def assign() -> None:
            nonlocal attempts
            attempts += 1
            with lock.open("r+") as writer:
                try:
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                location = {"machine": remote.local_machine(), "path": str(tree.checkout), "state": "present"}
                _ = assignments.enter_context(fixture.staff_path(UNIT, worktree=location))

        with at_final_check(assign, after_journal=True):
            fixture.expect_purged(tree, fixture.checkpoint())
        assert attempts == 1
        assert record.read_bytes() == initial, "staff assignment acquired the lock after the final check"


def expect_replay_claim(fixture: Fixture, variant: str) -> None:
    tree = fixture.tree

    def stop() -> None:
        raise InterruptedError("stop after saving the pending purge")

    if variant == "new":
        tree.claim.unlink()
    with at_final_check(stop, after_journal=True):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    seal = tree.claim.with_name("replacement")
    canary(seal)
    _ = seal.replace(tree.claim)
    before = tuple(map(contents, fixture.keep_paths(tree)))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    assert any(str(tree.claim) in reason for reason in result.reasons), result
    assert tuple(map(contents, fixture.keep_paths(tree))) == before
    fixture.verify_survivors()


def expect_replay_progress(fixture: Fixture, variant: str) -> None:
    tree = fixture.tree
    rename = os.rename
    capture: list[Path] = []
    sidecar = tree.output.with_name(tree.output.name + ".lock")
    candidate = sidecar if variant == "sidecar-capture" else tree.claim
    if variant == "sidecar-capture":
        sidecar.touch()
    candidate_parent = candidate.parent.stat()

    def stop() -> None:
        raise InterruptedError("stop after removal started")

    def capture_claim(source: str | Path, target: str | Path, *, src_dir_fd: int | None = None,
                      dst_dir_fd: int | None = None) -> None:
        rename(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if (source == candidate.name and src_dir_fd is not None and dst_dir_fd is not None
                and os.path.samestat(os.fstat(src_dir_fd), candidate_parent)):
            destination = os.fstat(dst_dir_fd)
            capture.extend(path / candidate.name for path in candidate.parent.glob(".removal-*")
                           if os.path.samestat(path.stat(), destination))
            raise InterruptedError("stop after capturing the side file")

    if variant in ("claim-capture", "sidecar-capture"):
        with mock.patch.object(os, "rename", capture_claim):
            result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
        assert len(capture) == 1 and capture[0].is_file(), capture
        removed = tree.output / "payload"
    elif variant == "after-output":
        with at_tree_check(tree.checkout, removal_guard.RemovalPass.DELETE, stop):
            result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
        removed = tree.output
        canary(tree.output / "replacement")
    else:
        with stop_before_entry(tree.output, "payload", stop):
            result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
        removed = tree.output / ".worktree-output-token"
        canary(tree.output / "new-work")
    assert isinstance(result, purge.WorktreePurgePending), result
    kept = (*fixture.keep_paths(tree), *capture)
    before = tuple(map(contents, kept))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    assert removed in result.removed, result
    assert all(path in result.kept for path in capture), result
    assert tuple(map(contents, kept)) == before
    fixture.verify_survivors()


def expect_report_without_lock_files(fixture: Fixture) -> None:
    tree = fixture.tree
    tree.claim.unlink()
    roots = Path.home(), build_folders.build_root()
    locks = tuple(sorted(path for root in roots for path in root.rglob("*.lock")))
    kept = fixture.keep_paths(tree)
    before = tuple(map(contents, kept))
    result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REPORT)
    assert result == purge.WorktreeWouldPurge(tree.checkout, tree.output, tree.entry), result
    assert tuple(sorted(path for root in roots for path in root.rglob("*.lock"))) == locks
    assert tuple(map(contents, kept)) == before
    fixture.verify_survivors()


class PurgeGit(Protocol):
    def __call__(self, path: Path, *arguments: str, fetch: bool = False,
                 accepted: tuple[int, ...] = (0,), input_text: str | None = None) -> str: ...


def expect_staff_write_during_scan(fixture: Fixture) -> None:
    tree = fixture.tree
    lock = staff.record_path().with_name(f"{staff.record_path().name}.lock")
    lock.touch()
    checked: set[str] = set()
    run = cast(PurgeGit, getattr(purge, "_git"))

    def write_staff(seam: str) -> None:
        with lock.open("r+") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            label = fixture.root / f"staff-{seam}"
            location = {"machine": remote.local_machine(), "path": str(label), "state": "present"}
            with fixture.staff_path("proof", kind="producer", worktree=location):
                assert str(label) in staff.record_path().read_text()
            checked.add(seam)

    def git_probe(path: Path, *arguments: str, fetch: bool = False, accepted: tuple[int, ...] = (0,),
                  input_text: str | None = None) -> str:
        if arguments[0] == "fetch":
            write_staff("fetch")
        return run(path, *arguments, fetch=fetch, accepted=accepted, input_text=input_text)

    remove = cast(GuardRemove, getattr(removal_guard, "_remove"))

    def scan_probe(target: removal_guard.CheckedCleanupPath, approval: removal_guard.ApprovedCleanup,
                   account: Callable[[str, os.stat_result], None] | None, *,
                   mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None:
        if target.path == tree.checkout and mode is removal_guard.RemovalPass.CHECK and "scan" not in checked:
            write_staff("scan")
        remove(target, approval, account, mode=mode)

    with mock.patch.object(purge, "_git", git_probe), mock.patch.object(removal_guard, "_remove", scan_probe):
        fixture.expect_purged(tree, fixture.checkpoint())
    assert checked == {"fetch", "scan"}, checked


def expect_report_checks_lease_after_fetch(fixture: Fixture) -> None:
    tree = fixture.tree
    run = cast(PurgeGit, getattr(purge, "_git"))
    lock = tree.output.with_name(tree.output.name + ".lock")
    lock.touch()
    acquired = False
    order: list[str] = []
    cargo = worktrees.hold_idle_target

    def cargo_after_origin(path: Path, stack: ExitStack) -> frozenset[int] | str:
        order.append("cargo")
        return cargo(path, stack)

    with ExitStack() as locks:
        def fetch_then_lock(path: Path, *args: str, fetch: bool = False, accepted: tuple[int, ...] = (0,),
                            input_text: str | None = None) -> str:
            nonlocal acquired
            result = run(path, *args, fetch=fetch, accepted=accepted, input_text=input_text)
            if args[0] in ("ls-remote", "fetch"):
                order.append(args[0])
            if args[0] == "fetch" and not acquired:
                with worktrees.move_lock(create=False):
                    held = locks.enter_context(lock.open("r+"))
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
            return result

        with (
            mock.patch.object(purge, "_git", fetch_then_lock),
            mock.patch.object(worktrees, "hold_idle_target", cargo_after_origin),
        ):
            fixture.expect_kept(purge.WorktreeInUse, f"folder lock held: {lock}", mode=purge.PurgeMode.REPORT)
    assert acquired, "the fixture did not acquire the lease during fetch"
    assert order == ["ls-remote", "fetch", "cargo"], order


def expect_pending_record_blocks_orphan_cleanup(fixture: Fixture) -> None:
    tree = fixture.tree
    shutil.rmtree(tree.output)

    def stop() -> None:
        raise InterruptedError("stop after saving the pending purge")

    with at_final_check(stop, after_journal=True):
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
    assert isinstance(result, purge.WorktreePurgePending), result
    root = build_folders.build_root()
    extra = tree.output.with_name("eligible-orphan")
    with build_folders.build_folder_claim_lock(extra, root, exclusive=True):
        pass
    captured = tree.claim.parent / ".removal-fixture" / "captured.lock"
    canary(captured)
    read = cast(Callable[[Path], object], getattr(purge, "_read_pending"))
    with mock.patch.object(purge, "_read_pending", wraps=read) as evidence:
        removed = purge.remove_orphan_claim_locks(root)
    evidence.assert_called_once_with(purge_journal(tree))
    assert removed == (tree.claim.with_name("eligible-orphan.lock"),), removed
    assert tree.claim.is_file() and captured.read_bytes() == PAYLOAD
    fixture.verify_survivors()


def expect_malformed_pending_stops_orphan_cleanup(fixture: Fixture) -> None:
    tree = fixture.tree
    shutil.rmtree(tree.output)
    pending = tree.record_path.parent.parent / "purges" / f"{'0' * 64}-{'0' * 32}.json"
    canary(pending)
    report = io.StringIO()
    with redirect_stdout(report):
        assert purge.remove_orphan_claim_locks(build_folders.build_root()) == ()
    assert tree.claim.is_file()
    assert str(pending) in report.getvalue() and "Skipped orphan claim cleanup" in report.getvalue()
    fixture.verify_survivors()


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
    name = ("remove_reviewed_purge_entries" if hasattr(cleanup_old_folders, "remove_reviewed_purge_entries")
            else "remove_reviewed_entries")
    remove = cast(Callable[..., None], getattr(cleanup_old_folders, name))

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

    with mock.patch.object(cleanup_old_folders, name, checked_remove):
        yield


class GuardRemove(Protocol):
    def __call__(self, checked: removal_guard.CheckedCleanupPath,
                 approval: removal_guard.ApprovedCleanup,
                 account: Callable[[str, os.stat_result], None] | None, *,
                 mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None: ...


@contextmanager
def at_tree_check(path: Path, phase: removal_guard.RemovalPass, action: Callable[[], None]) -> Generator[None]:
    name = ("_remove_for_purge" if phase is removal_guard.RemovalPass.DELETE
            and hasattr(removal_guard, "_remove_for_purge") else "_remove")
    remove = cast(GuardRemove, getattr(removal_guard, name))

    def checked_remove(checked: removal_guard.CheckedCleanupPath, approval: removal_guard.ApprovedCleanup,
                       account: Callable[[str, os.stat_result], None] | None, *,
                       mode: removal_guard.RemovalPass = removal_guard.RemovalPass.DELETE) -> None:
        if checked.path == path and mode is phase:
            action()
        remove(checked, approval, account, mode=mode)

    with mock.patch.object(removal_guard, name, checked_remove):
        yield


def expect_race(fixture: Fixture, scope: AbstractContextManager[None], before: list[tuple[Contents, ...]],
                wanted: str, paths: tuple[Path, ...]) -> None:
    tree = fixture.tree
    local_refs = refs(fixture.main)
    sidecars = tuple(base.with_suffix(".lock") for base in (tree.checkout, tree.output))
    sidecar_contents = tuple(map(contents, sidecars))
    with scope:
        result = purge.purge_finished_worktree(tree.record, fixture.checkpoint(), purge.PurgeMode.REMOVE)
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
def stop_before_entry(folder: Path, entry: str, stop: Callable[[], None]) -> Generator[None]:
    unlink = os.unlink
    folder_status = folder.stat()

    def unlink_entry(name: str, *, dir_fd: int | None = None) -> None:
        if name == entry and dir_fd is not None:
            parent = os.fstat(dir_fd)
            captured = any(os.path.samestat(path.stat(), parent) for path in folder.glob(".removal-*"))
            if os.path.samestat(parent, folder_status) or captured:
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

    if variant in ("before", "replaced"):
        scope = at_final_check(stop, after_journal=True)
        kept, removed = paths, ()
    else:
        kept = tree.checkout, tree.entry
        removed = (tree.output / ".worktree-output-token", tree.output / "payload", tree.output)
        scope = at_tree_check(tree.checkout, removal_guard.RemovalPass.DELETE, stop)
    with scope:
        result = purge.purge_finished_worktree(tree.record, checkpoint, purge.PurgeMode.REMOVE)
    assert result == purge.WorktreePurgePending(kept, (stopped,), removed), result
    pending = purge_journal(tree)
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
                            "untracked: new-work")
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
        cls.sandbox = RemovalSandbox(root / "fixture", git_program=Path(program).resolve(),
                                     open_fixture_parent=True, timeout=230)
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

    def test_uses_advertised_main_when_local_tracking_ref_is_stale(self) -> None:
        self.prove("fresh-origin")

    def test_damaged_plan_keeps_hold_when_git_still_registers_checkout(self) -> None:
        self.prove("wrong-registration-plan")

    def test_header_only_retry_requires_a_move_record(self) -> None:
        self.prove("move-without-record")

    def test_version_three_removal_events_resume_the_hold(self) -> None:
        self.prove("version-three")

    def test_preserves_local_files_in_uninitialized_submodule(self) -> None:
        self.prove("submodule")

    def test_preserves_commits_in_head_reflog_after_switching_back(self) -> None:
        self.prove("detached-reflog")

    def test_refuses_registration_entries_outside_the_allow_list(self) -> None:
        self.prove("worktree-registration", "root-ref", "worktree-ref", "bisect", "rewritten", "log", "unknown")

    def test_permits_fetch_head_and_landed_orig_head(self) -> None:
        self.prove("permitted-registration")

    def test_checks_old_commit_id_in_head_reflog(self) -> None:
        self.prove("old-head-reflog")

    def test_keeps_output_with_missing_changed_or_replaced_token(self) -> None:
        self.prove("output-identity", "missing", "changed", "replaced")

    def test_keeps_uncertain_allocations_after_either_sync_or_assignment_stop(self) -> None:
        self.prove("allocation-stop", "target-sync", "source-sync", "save-assignment")

    def test_refuses_mount_at_claim_directory(self) -> None:
        mount = self.sandbox.build / ".build-claim-locks"
        if sys.platform == "darwin":
            self.prove_mac_mount(mount, "claims", case="claim-mount")
        else:
            self.sandbox.bind_source.mkdir()
            self.prove("claim-mount", sandbox=replace(self.sandbox, bind_target=mount))

    def test_keeps_file_replaced_after_final_stat(self) -> None:
        self.prove("late-file")

    def test_keeps_both_paths_when_output_changes_after_check(self) -> None:
        self.prove("late-output")

    def test_head_change_during_output_deletion_stops_the_checkout_hold(self) -> None:
        self.prove("late-registration-head")

    def test_staff_assignment_lock_stops_removal(self) -> None:
        self.prove("staff-held")
        self.prove("late-staff")

    def test_report_names_a_held_staff_lock(self) -> None:
        self.prove("staff-held", "report")

    def test_replay_keeps_a_new_claim_file(self) -> None:
        self.prove("replay-claim", "new")

    def test_replay_keeps_a_replaced_claim_file(self) -> None:
        self.prove("replay-claim", "replaced")

    def test_replay_reports_files_removed_before_interruption(self) -> None:
        self.prove("replay-progress", "file")

    def test_replay_reports_captured_claim_and_removals(self) -> None:
        self.prove("replay-progress", "claim-capture", "sidecar-capture")

    def test_replay_refuses_a_replacement_after_output_removal(self) -> None:
        self.prove("replay-progress", "after-output")

    def test_report_does_not_create_lock_files(self) -> None:
        self.prove("report-locks")

    def test_staff_can_write_during_git_fetch_and_tree_scan(self) -> None:
        self.prove("staff-write")

    def test_report_checks_lease_acquired_during_fetch(self) -> None:
        self.prove("late-lease")

    def test_orphan_cleanup_reads_pending_once_and_keeps_captures(self) -> None:
        self.prove("orphan-pending")

    def test_malformed_pending_record_stops_orphan_cleanup(self) -> None:
        self.prove("orphan-malformed")

    def test_allocation_collision_keeps_competing_token_and_discards_the_stage(self) -> None:
        self.prove("allocation-collision", "competing")

    def test_allocation_collision_keeps_unexpected_entries_and_cleanup_failures(self) -> None:
        self.prove("allocation-collision", "entry", "failure")

    def test_checkout_hold_preserves_process_cwd_and_open_files(self) -> None:
        self.prove("hold-process", "cwd", "file")

    def test_checkout_hold_preserves_process_root_and_mapped_files(self) -> None:
        self.prove("hold-process", "root", "mapping")

    def test_checkout_hold_keeps_newer_ctime_and_notifies_bob(self) -> None:
        self.prove("hold-ctime")

    def test_hold_replays_an_interrupted_rename(self) -> None:
        self.prove("hold-interrupt")

    def test_hold_requires_path_scan_without_pwd(self) -> None:
        self.prove("hold-scan", "complete")

    def test_hold_keeps_incomplete_path_scan(self) -> None:
        self.prove("hold-scan", "incomplete")

    def test_hold_fingerprints_once(self) -> None:
        self.prove("hold-fingerprint")

    def test_changed_attribute_before_cutoff_keeps_hold(self) -> None:
        self.prove("hold-attribute")

    def test_unreadable_attributes_keep_checkout(self) -> None:
        self.prove("unreadable-attributes")

    def test_torn_tail_keeps_hold_and_reports_once(self) -> None:
        self.prove("torn-hold-tail")

    def test_scan_hold_while_registration_pending(self) -> None:
        self.prove("hold-pending")

    def test_restore_replacement(self) -> None:
        self.prove("hold-restore", "replaced")

    def test_restore_collision_keeps_actual_capture(self) -> None:
        self.prove("hold-restore", "collision")

    def test_reused_checkout_path_keeps_older_hold_ticket(self) -> None:
        self.prove("hold-reused")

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

    def prove_mac_mount(self, mount: Path, variant: str, *, case: str = "mount") -> None:
        device = ToolFolderMountRemovalTests("test_does_not_follow_a_bind_mount_inside_the_leftover")
        local = self.sandbox.host_path(mount)
        local.mkdir(parents=True)
        image = self.sandbox.fixture / f"purge-{variant}.dmg"
        _ = device.disk_image("create", "-size", "16m", "-fs", "HFS+", "-layout", "NONE",
                              "-type", "UDIF", str(image))
        with device.attach_image(image, local):
            if case == "mount":
                self.prove(case, variant)
            else:
                self.prove(case)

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
