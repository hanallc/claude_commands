"""Test worktrees landed."""
from __future__ import annotations
import io
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import socket
import subprocess
import tempfile
from types import SimpleNamespace
from typing import cast, override
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from dataclasses import replace
from scripts.direct import phase_reservation, plan_history
from unittest.mock import Mock, patch
from uuid import uuid4
from scripts.agents import pane_record, remote
from scripts.lib import build_folder_lock, build_folders, checkout_safety, finished_output, process_start, removal_guard, scratch
from scripts.lib.berth_test_support import write_unconfigured_berth
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import fix_return
from scripts.production import staff
from scripts.worktree import finished_worktrees, settings_template, worktree_records, worktrees
from scripts.worktree.settings_template_test_support import copy_settings_template
from scripts.worktree.test_worktrees import WorktreeLayoutFixture


def fixture_claim(tree: Path, tools: Path, target: str, *, retry: bool = False, rewritten: bool = False,
                  protected: str = "HEAD") -> dict[str, str]:
    """Use a private ledger in gate guests that lack cargo-berth. An open claim protects the commit `protected`."""
    from scripts.direct.test_phase_reservation import checkout_board

    board = checkout_board(tree)
    command = tools / "cargo-berth"
    _ = command.write_text(f"""#!{sys.executable}
import json
import subprocess
import sys
from pathlib import Path

verb, *args = sys.argv[1:]
claims = ["fixture-claim", "second-claim"] if {retry!r} else ["fixture-claim"]
claim = args[args.index("--reservation") + 1] if "--reservation" in args else args[-2] if verb == "release" else ""
ledger = Path(__file__).with_name(claim + ".json")
if verb == "board" and "--reservation" in args and ledger.is_file():
    print(ledger.read_text())
elif verb == "board" and "--reservation" in args:
    tip = subprocess.run(["git", "rev-parse", {protected!r}], capture_output=True, text=True, check=True).stdout.strip()
    print(json.dumps(dict(payload=dict(data=dict(
        reservation_id=claim, lifecycle=dict(status="outstanding", protected_tip=tip))))))
elif verb == "board":
    board = json.loads({json.dumps(board)!r})
    entries = board["payload"]["data"]["targets"][0]["reservations"]
    entries[:] = [dict(entries[0], reservation_id=name) for name in claims
                  if not ledger.with_name(name + ".json").is_file()]
    print(json.dumps(board))
elif verb == "release" and claim in claims and args[-1] == "--json":
    assert Path.cwd() == Path({str(tree)!r})
    if "--abandon" in args:
        status = "released"
        disposition = dict(kind="abandoned", evidence=args[args.index("--why") + 1])
    elif subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD", {target!r}]).returncode == 0:
        status = "integrated"
        disposition = dict(kind="rewritten_integration" if {rewritten!r} else "integrated")
    else:
        status = "outstanding"
        disposition = dict(kind="outstanding")
    lifecycle = dict(status="outstanding" if status == "outstanding" else "released_after_checkpoint",
                     disposition=disposition)
    data = dict(reservation_id=claim, lifecycle=lifecycle)
    if claim == "second-claim" and not ledger.with_suffix(".retry").is_file():
        ledger.with_suffix(".retry").touch()
        status = "outstanding"
        disposition = dict(kind="outstanding")
    elif status != "outstanding":
        ledger.write_text(json.dumps(dict(payload=dict(data=data))))
    release = dict(status="released", reservation_id=claim, disposition=disposition)
    if status == "outstanding":
        release = dict(status="checkpointed", reservation_id=claim, pending_paths=["code.txt"])
    print(json.dumps(dict(verb=verb, status=status, reservations=[claim],
                          payload=dict(kind="release", data=release))))
else:
    sys.exit(1)
""")
    command.chmod(0o755)
    return {"reservation_id": "fixture-claim", "coordination_run_id": "fixture-run"}


NO_HOLDER_LINE = ("Send this line to the showrunner: no staff row holds the kept-branches duty. "
                  + "Run: agents duty move kept-branches --to <staff>")

class WorktreeLifecycleTests(WorktreeLayoutFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        tools = self.root / "unconfigured"
        tools.mkdir()
        write_unconfigured_berth(tools)
        self.environment["PATH"] = str(tools) + os.pathsep + self.environment["PATH"]

    def test_merged_checkpoint_and_plan_shrink_end_all_recorded_items(self) -> None:
        for branch in ("checkpoint", "ancestor-with-earlier-target-date", "without-branch-config",
                       "protected-origin", "protected-origin-ahead", "protected-origin-unknown-commit"):
            with self.subTest(branch=branch):
                if branch != "checkpoint":
                    self.setUp()
                tree = self.trees / branch
                self.make(tree, branch)
                commit_dates: dict[str, str] = {} if branch == "checkpoint" else {
                    "GIT_COMMITTER_DATE": "2030-01-02T00:00:00+00:00",
                    "GIT_AUTHOR_DATE": "2030-01-02T00:00:00+00:00"}
                with patch.dict(self.environment, commit_dates):
                    _ = self.commit(tree, "code.txt", "checkpoint\n")
                self.publish(tree, branch)
                if branch == "checkpoint":
                    self.land(branch)
                    _ = self.commit(tree, "docs/plans/phase.md", "# Completed phase\n")
                    self.publish(tree, branch)
                else:
                    _ = self.git(self.merge_tree, "merge", "--ff-only", branch)
                    with patch.dict(self.environment, {
                            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
                            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00"}):
                        _ = self.commit(self.merge_tree, "code.txt", "later target work\n")
                    self.publish(self.merge_tree, "integration")

                if branch == "without-branch-config":
                    _ = self.git(self.repository, "config", "--local", "--remove-section", f"branch.{branch}")
                protected = branch.startswith("protected-origin")
                if branch in ("protected-origin-ahead", "protected-origin-unknown-commit"):
                    writer = self.root / "writer"
                    _ = self.git(self.root, "clone", "--branch", branch, str(self.origin), str(writer))
                    advance = self.commit(writer, "remote-only.txt", "Only on origin.\n")
                    self.publish(writer, branch)
                    if branch == "protected-origin-ahead":
                        _ = self.git(self.repository, "fetch", "origin", branch)
                    else:
                        missing = self.command(self.repository, ["git", "cat-file", "-e", f"{advance}^{{commit}}"])
                        self.assertNotEqual(missing.returncode, 0)
                before = self.git(self.origin, "rev-parse", f"refs/heads/{branch}")
                if protected:
                    other_checkout = self.root / "other-production"
                    _ = self.git(self.root, "clone", "--branch", branch, str(self.origin), str(other_checkout))
                    document = other_checkout / "production.md"
                    _ = document.write_text("# Other production\n")
                    with patch.dict(os.environ, self.environment, clear=True):
                        identity = staff.StaffId(str(uuid4()))
                        _ = staff.ensure("showrunner", name="other", runtime_id=identity,
                                         doc=staff.LiveDoc(socket.gethostname().split(".", 1)[0], document))
                if branch != "protected-origin-unknown-commit":
                    cleanup = self.cleanup_result(tree)
                    self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
                    self.assertEqual(cleanup.stdout.splitlines(), ["cleanup: all work is on the target branch"])
                results = self.finish_landed()

                self.assertEqual(results, [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
                if branch == "checkpoint":
                    self.assertEqual((self.merge_tree / "code.txt").read_text(), "checkpoint\n")
                else:
                    self.assertEqual((self.merge_tree / "code.txt").read_text(), "later target work\n")
                self.assertTrue(tree.is_dir())
                self.assertTrue(self.record_path(tree).is_file())
                self.assertEqual(self.git(self.origin, "rev-parse", f"refs/heads/{branch}"), before)

    def test_end_landed_reads_the_origin_heads_once_for_all_present_worktrees(self) -> None:
        trees = [self.trees / name for name in ("first", "second", "third")]
        for tree in trees:
            self.make(tree, tree.name)
            checkpoint = self.commit(tree, f"{tree.name}.txt", "landed\n")
            self.publish(tree, tree.name)
            _ = self.git(self.merge_tree, "cherry-pick", "-x", checkpoint)
        self.publish(self.merge_tree, "integration")
        reads: list[tuple[str, ...]] = []
        run_git = worktrees.git

        def counted(repo: Path, *arguments: str, check: bool = True,
                    input_text: str | None = None) -> subprocess.CompletedProcess[str]:
            if arguments[:2] == ("ls-remote", "--heads"):
                reads.append(arguments)
            return run_git(repo, *arguments, check=check, input_text=input_text)

        with patch.dict(os.environ, self.environment, clear=True), patch.object(worktrees, "git", counted):
            results = worktrees.end_landed(self.repository, "integration")

        self.assertCountEqual([(result.path, result.reason) for result in results if isinstance(result, worktrees.Kept)],
                              [(tree, "the checkout landed and requires manual review") for tree in trees])
        self.assertEqual(len(reads), 1, reads)

    def test_end_landed_reads_the_origin_heads_once_for_all_absent_records(self) -> None:
        # A batch resume scans the absent records once for each row. A network read for each record made a row take minutes.
        trees = [self.trees / name for name in ("first", "second", "third")]
        tips: dict[Path, str] = {}
        for tree in trees:
            self.make(tree, tree.name)
            tips[tree] = self.commit(tree, f"{tree.name}.txt", "landed\n")
            self.publish(tree, tree.name)
            self.land(tree.name)
            if tree is trees[0]:
                _ = self.git(self.merge_tree, "push", "origin", "integration:main")
            _ = self.git(self.repository, "worktree", "remove", str(tree))
        reads: list[tuple[str, ...]] = []
        run_git = worktrees.git

        def counted(repo: Path, *arguments: str, check: bool = True,
                    input_text: str | None = None) -> subprocess.CompletedProcess[str]:
            if "ls-remote" in arguments and "--get-url" not in arguments:
                reads.append(arguments)
            return run_git(repo, *arguments, check=check, input_text=input_text)

        with patch.dict(os.environ, self.environment, clear=True), patch.object(worktrees, "git", counted):
            results = worktrees.end_landed(self.repository, "integration")

        self.assertCountEqual(
            [(type(result).__name__, result.path) for result in results],
            [("Ended", trees[0]), ("Kept", trees[1]), ("Kept", trees[2])])
        self.assertCountEqual(
            [result.reason for result in results if isinstance(result, worktrees.Kept)],
            [f"{tree.name}: work has not reached main (local, origin): {tips[tree]}" for tree in trees[1:]])
        self.assertEqual(len(reads), 1, reads)

    def test_cherry_picked_content_ends_under_a_different_commit_hash(self) -> None:
        tree, branch = self.trees / "cherry", "cherry"
        self.make(tree, branch)
        checkpoint = self.commit(tree, "code.txt", "cherry-picked\n")
        self.publish(tree, branch)
        _ = self.git(self.merge_tree, "cherry-pick", "-x", checkpoint)
        self.publish(self.merge_tree, "integration")

        results = self.finish_landed()

        self.assertEqual(results, [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
        self.assertEqual((self.merge_tree / "code.txt").read_text(), "cherry-picked\n")
        self.assertTrue(tree.is_dir())
        self.assertTrue(self.record_path(tree).is_file())
        _ = self.git(self.merge_tree, "push", "origin", "integration:main")
        _ = self.git(self.repository, "worktree", "remove", str(tree))
        before = self.repository_state()
        self.assertEqual(self.finish_landed(),
                         [{"kind": "Kept", "path": str(tree),
                           "detail": f"{branch}: work has not reached main (local, origin): {checkpoint}"}])
        self.assertEqual(self.repository_state(), before)

    def test_allow_existing_reuses_unrecorded_checkouts_without_adoption(self) -> None:
        self.layout_fixture(source=self.repository)
        for owner, tree, merge_branch in (
            ("style", self.trees / "origin/style/worktree", ""),
            ("restored", self.root / "legacy-checkout", "integration"),
        ):
            with self.subTest(owner=owner):
                branch = f"{owner}-worktree"
                _ = self.git(self.repository, "worktree", "add", "-b", branch, str(tree), self.base)
                head = self.commit(tree, "code.txt", f"{owner} work\n")
                with patch.dict(os.environ, self.environment, clear=True):
                    layout = worktrees.unit_checkout_output(tree, "origin", owner)
                    reused = worktrees.create_checkout(
                        tree, self.merge_tree, build_folders.ExistingWorktreeBranch(branch), layout,
                        owner=owner, merge_branch=merge_branch, allow_existing=True)
                    self.assertIsNone(worktree_records.checkout_record(tree))
                self.assertEqual(reused, tree)
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), head)
                self.assertFalse((tree / "target").is_symlink())

    def test_landed_worktree_lists_its_assigned_output(self) -> None:
        self.layout_fixture(source=self.repository)
        tree, branch = self.trees / "origin/demo/probe", "demo-probe"
        with patch.dict(os.environ, self.environment, clear=True):
            layout = worktrees.output_record("origin", "demo", "probe")
            _ = worktrees.create_checkout(tree, self.repository, build_folders.NewWorktreeBranch(branch, "HEAD"),
                                          layout, owner="demo", merge_branch="integration")
        _ = (layout.output / ".rustc_info.json").write_text("build output")
        _ = self.commit(tree, "code.txt", "landed\n")
        self.publish(tree, branch)
        self.land(branch)
        self.assertEqual(self.finish_landed(reviewed=(layout.output, tree)), [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
        self.assertEqual((layout.output / ".rustc_info.json").read_text(), "build output")
        self.assertTrue(tree.is_dir())
        self.assertTrue(self.record_path(tree).is_file())

    def test_landed_worktree_keeps_an_existing_removal_mark(self) -> None:
        tree, branch = self.trees / "recorded-output", "recorded-output"
        self.make(tree, branch)
        _ = self.commit(tree, "code.txt", "landed\n")
        self.publish(tree, branch)
        self.land(branch)
        mark = scratch.cargo_removal_mark(tree)
        scratch.atomic_record(mark, [])
        for _attempt in range(2):
            self.assertEqual(self.finish_landed(reviewed=(tree,)),
                             [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
            self.assertTrue(mark.is_file())
            self.assertTrue(tree.is_dir())

    def test_end_landed_keeps_a_present_record_and_branch_for_another_merge_branch(self) -> None:
        tree, branch, path, saved, tip = self.landed_on_main_for_another_merge_branch()

        self.assertEqual(self.finish_landed(), [])

        self.assertEqual(worktree_records.read_record(path), saved)
        for repository in (self.repository, self.origin):
            self.assertEqual(self.git(repository, "rev-parse", f"refs/heads/{branch}"), tip)
        self.assertTrue(tree.is_dir())

    def test_end_landed_ends_an_absent_record_of_another_merge_branch_on_main(self) -> None:
        # A unit's merge branch can stop running checkpoints; another production's run still ends it.
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree, branch, path, _saved, _tip = self.landed_on_main_for_another_merge_branch()
        _ = self.git(self.repository, "worktree", "remove", str(tree))

        self.assertEqual(self.finish_landed(), [{"kind": "Ended", "path": str(tree), "detail": branch}])

        self.assert_ended(tree, branch)
        self.assertFalse(path.exists())

    def test_end_landed_ends_an_absent_record_with_no_work_of_its_own(self) -> None:
        # The keep for a tree with no commit of its own protects a tree in use. A gone tree has no user.
        for reason in ("no-commit", "target-merge-only"):
            with self.subTest(reason=reason):
                if reason != "no-commit":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / reason
                self.make(tree, reason)
                if reason == "target-merge-only":
                    _ = self.commit(self.merge_tree, "target.txt", "new target work\n")
                    self.publish(self.merge_tree, "integration")
                    _ = self.git(self.merge_tree, "push", "origin", "integration:main")
                    _ = self.git(tree, "fetch", "origin", "integration")
                    _ = self.git(tree, "merge", "--no-ff", "origin/integration", "-m", "Merge the target")
                    self.publish(tree, reason)
                    self.land(reason)
                    _ = self.git(self.merge_tree, "push", "origin", "integration:main")
                _ = self.git(self.repository, "worktree", "remove", str(tree))

                self.assertEqual(self.finish_landed(), [{"kind": "Ended", "path": str(tree), "detail": reason}])

                self.assert_ended(tree, reason)

    def test_finish_removes_a_worktree_on_main_and_its_branches(self) -> None:
        for name in ("landed", "no-own-commit", "picked"):
            with self.subTest(name=name):
                if name != "landed":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / name
                self.make(tree, name)
                if name == "landed":
                    _ = self.on_main(tree, name)
                if name == "picked":
                    _ = self.picked_on_main(tree, name)

                result = self.finish_worktree(tree)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"finished {tree}: removed the checkout, its build output and "
                                                + f"branch {name} here and on origin\n")
                self.assert_ended(tree, name)

    def test_finish_rechecks_the_checkout_after_the_move_lock_wait(self) -> None:
        for case in ("free", "dirty", "busy", "timeout", "automatic", "branch", "output"):
            with self.subTest(case=case):
                if case != "free":
                    self.setUp()
                config = Path(self.environment["CONF_DIR"])
                _ = write_config_fixture(config / "lint.conf", "disk_cleanup.lock_wait_seconds=11\ndisk_cleanup.lock_retry_seconds=3\n")
                _ = write_config_fixture(config / "build_folders.conf", f"roots.workspace={self.trees}\n")
                if case == "output":
                    tree, branch, output = self.landed_with_output()
                else:
                    tree = self.trees / case
                    branch = case
                    self.make(tree, branch)
                    output = tree
                if case in ("automatic", "branch", "output"):
                    _ = self.git(self.repository, "worktree", "remove", str(tree))
                notes = tree / "notes.txt"
                if case == "busy":
                    _ = notes.write_text("unsaved")
                waits: list[float] = []
                clock = SimpleNamespace(monotonic=lambda: sum(waits))
                with (patch.dict(os.environ, self.environment, clear=True),
                      patch.object(build_folder_lock, "time", clock),
                      patch.object(finished_worktrees, "time", clock),
                      patch.object(checkout_safety, "process_directories") as scan,
                      patch.object(finished_worktrees, "program_name", return_value="editor")):
                    scan.return_value = checkout_safety.ProcessDirectoriesRead(())
                    folder = worktrees.move_folder()
                    folder.mkdir(parents=True, exist_ok=True)
                    with (folder / "move.lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)

                        def release(seconds: float) -> None:
                            waits.append(seconds)
                            if case != "timeout" and case != "output":
                                fcntl.flock(lock, fcntl.LOCK_UN)
                            if case == "busy":
                                scan.return_value = checkout_safety.ProcessDirectoriesRead((
                                    checkout_safety.ProcessDirectory(os.getpid(), tree),))
                            if case == "dirty":
                                _ = notes.write_text("unsaved")

                        clock.sleep = release
                        if case == "automatic":
                            result_row, = worktrees.end_landed(self.repository, "integration")
                            self.assertEqual(result_row, worktrees.Kept(tree, "another worktree move is in progress"))
                            self.assertEqual(waits, [])
                            continue
                        stdout, stderr = io.StringIO(), io.StringIO()
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            code = finished_worktrees.finish_command(tree, discard=case == "busy")
                        result = subprocess.CompletedProcess(["finish"], code, stdout.getvalue(), stderr.getvalue())
                notice = f"{tree}: waits for another worktree command, at most 11 seconds"
                self.assertEqual(result.stdout.splitlines().count(notice), 1, result.stdout + result.stderr)
                if case in ("timeout", "output"):
                    self.assertEqual(waits, [3, 3, 3, 2])
                    prefix = "the checkout is removed; its build output stays: " if case == "output" else ""
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f"{output} kept: {prefix}another worktree command held the move lock for 11 seconds", result.stdout)
                    self.assertTrue(output.is_dir())
                elif case in ("dirty", "busy"):
                    self.assertEqual(result.returncode, 4 if case == "dirty" else 1, result.stdout + result.stderr)
                    self.assertEqual(notes.read_text(), "unsaved")
                    if case == "busy":
                        self.assertIn(f"your own session (editor, pid {os.getpid()}) in {tree}", result.stdout)
                else:
                    self.assertEqual(waits, [3])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_ended(tree, branch)

    def test_finish_releases_checkout_reservations(self) -> None:
        for recorded in (False, True):
            for merged in (False, True):
                for discard in (False, True):
                    with self.subTest(recorded=recorded, merged=merged, discard=discard):
                        if recorded or merged or discard:
                            self.setUp()
                        self.check_finish_release(recorded, merged, discard)

        with self.subTest(retry=True):
            self.setUp()
            self.check_finish_release(True, True, False, retry=True)

        with self.subTest(rewritten=True):
            self.setUp()
            self.check_finish_release(True, True, True, rewritten=True)

    def check_finish_release(self, recorded: bool, merged: bool, discard: bool, *,
                             retry: bool = False, rewritten: bool = False) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "topic"
        self.make(tree, tree.name)
        target = "integration" if merged else "unit-home"
        if not retry and not rewritten and shutil.which("cargo-berth"):
            self.environment["PATH"] = os.environ["PATH"]
            init = self.command(tree, ["cargo-berth", "init", "--json"])
            self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
            claim = self.command(tree, ["cargo-berth", "claim", "--target", target, "code.txt", "--json"])
            self.assertEqual(claim.returncode, 0, claim.stdout + claim.stderr)
            data = cast(dict[str, str], json.loads(claim.stdout)["payload"]["data"])
        else:
            data = fixture_claim(tree, self.root / "unconfigured", target, retry=retry, rewritten=rewritten)
        reservation = data["reservation_id"]
        tip = self.on_main(tree, tree.name)
        run = self.root / "run"
        directory = phase_reservation.phase_directory(run, "2")
        second = phase_reservation.phase_directory(run, "3")
        if recorded:
            run.mkdir()
            self.environment["UNIT_HISTORY_DIR"] = str(run / "history")
            staff_file = Path(self.environment["STAFF_FILE"])
            record = staff.StaffSnapshot.decode(staff_file.read_text())
            rows = tuple(replace(row, run=staff.OpenRun(run)) if row.kind == "unit" else row for row in record.rows)
            _ = staff_file.write_text(replace(record, rows=rows).encode())
            _ = (run / plan_history.STATE_FILENAME).write_text('{"open_phases":[]}')
            with patch.dict(os.environ, self.environment, clear=True):
                claims = [(directory, "2", reservation)]
                if retry:
                    claims.append((second, "3", "second-claim"))
                for folder, phase, claim_id in claims:
                    _ = phase_reservation.enroll(folder, phase, "board_ready")
                    _ = (folder / phase_reservation.WORKTREE_FILE).write_text(str(tree))
                    acquisition = phase_reservation.Acquisition(claim_id, data["coordination_run_id"], self.base)
                    self.assertTrue(phase_reservation.record_active(folder, acquisition))

        if retry:
            refused = self.finish_worktree(tree, discard=discard)
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn(f"{tree} kept: reservation second-claim", refused.stdout)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
            self.assertEqual(phase_reservation.read_state(second)["kind"], phase_reservation.ACTIVE)
        result = self.finish_worktree(tree, discard=discard)
        if not merged and not discard:
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(f"{tree} kept: reservation {reservation}", result.stdout)
            self.assertIn("outstanding", result.stdout)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
            if recorded:
                self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
            return
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_ended(tree, tree.name)
        if recorded:
            self.assertEqual(phase_reservation.read_state(directory), {})
        if retry:
            self.assertEqual(phase_reservation.read_state(second), {})
        board = self.command(self.merge_tree, ["cargo-berth", "board", "--reservation", reservation, "--json"])
        self.assertEqual(board.returncode, 0, board.stdout + board.stderr)
        disposition = cast(dict[str, str], json.loads(board.stdout)["payload"]["data"]["lifecycle"]["disposition"])
        expected = "rewritten_integration" if rewritten else "integrated"
        self.assertEqual(disposition["kind"], expected if merged else "abandoned")
        if not merged:
            self.assertEqual((self.state / worktrees.DISCARD_LOG).read_text().splitlines(), [disposition["evidence"]])

    def landed_with_output(self) -> tuple[Path, str, Path]:
        self.layout_fixture(source=self.repository)
        tree, branch = self.trees / "origin/fixture-unit/probe", "fixture-unit-probe"
        with patch.dict(os.environ, self.environment, clear=True):
            layout = worktrees.output_record("origin", "fixture-unit", "probe")
            _ = worktrees.create_checkout(tree, self.repository, build_folders.NewWorktreeBranch(branch, "HEAD"),
                                          layout, owner="fixture-unit", merge_branch="integration")
        _ = (layout.output / ".rustc_info.json").write_text("build output")
        _ = self.on_main(tree, branch)
        build, read_guard = self.root / "build", removal_guard.read

        def fixture_guard(*, names: removal_guard.KnownNames | None = None, allow_missing_root: bool = False,
                          **_fixed: object) -> removal_guard.RemovalGuard:
            # The fixture build root replaces /build and the mount table.
            return read_guard(build_top=build, names=names, allow_missing_root=allow_missing_root,
                              mount_reader=lambda: (Path("/"), build))

        def no_build_use(_path: Path, _guard: removal_guard.RemovalGuard, *_rest: object, **_options: object) -> str:
            return ""

        # No build runs in the fixture output; the host process scan is outside this test.
        _ = self.enterContext(patch.object(removal_guard, "read", fixture_guard))
        _ = self.enterContext(patch.object(finished_output, "form_folder_use", no_build_use))
        return tree, branch, layout.output

    def test_finish_distinguishes_a_held_lock_from_a_fixed_folder(self) -> None:
        tree, _, output = self.landed_with_output()
        run = output / "test-runs/rfixture1"
        fixed = run / "verify-mac-example/case-build/case/mac"
        fixed.mkdir(parents=True)
        proof = fixed / "proof"
        _ = proof.write_text("fixed output")
        _ = build_folders.lease_path(run).write_text(json.dumps({
            "test_run": True, "released": False, "pid": 2147483647, "process_start": "123",
        }))
        with fixed.with_suffix(".lock").open("w+b") as lock:
            build_folder_lock.mark_lock(lock.fileno())
        _ = build_folders.lease_path(fixed).write_text(json.dumps({
            "machine": "mac", "repository": "case", "unit": "verify", "pid": 2147483647,
        }))

        def assert_kept(reason: str) -> None:
            with finished_output.form_folder_locks(output) as result:
                self.assertEqual(result, reason)
            finished = self.finish_worktree(tree)
            self.assertEqual(finished.returncode, 1, finished.stdout + finished.stderr)
            self.assertEqual(finished.stdout, f"{tree} kept: the build output {output} is in use: {reason}\n")
            self.assertEqual((output / ".rustc_info.json").read_text(), "build output")
            self.assertEqual(proof.read_text(), "fixed output")
            self.assertTrue(tree.is_dir())

        with run.with_suffix(".lock").open("w+b") as lock:
            build_folder_lock.mark_lock(lock.fileno())
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert_kept("the folder or a child holds a lease")
        assert_kept(f"{fixed}: cannot remove a fixed build folder: lease {fixed}.lease.json holds machine mac, repository case")

    def test_finish_removes_the_assigned_build_output(self) -> None:
        tree, branch, output = self.landed_with_output()
        result = self.finish_worktree(tree)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(os.path.lexists(output))
        self.assertFalse(os.path.lexists(tree))
        self.assert_ended(tree, branch)

    def test_finish_retries_a_refused_output_removal(self) -> None:
        tree, branch, output = self.landed_with_output()
        with patch.object(finished_output, "remove_finished_output", return_value=removal_guard.Kept("busy")):
            result = self.finish_worktree(tree)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{output} kept: the checkout is removed; its build output stays: busy", result.stdout)
        self.assertFalse(tree.exists())
        self.assertFalse(tree.with_name(tree.name + ".lock").exists())
        self.assertFalse(tree.with_name(tree.name + ".lease.json").exists())
        self.assertTrue(self.record_path(tree).is_file())
        self.assertTrue((output / ".rustc_info.json").is_file())

        retry = self.finish_worktree(tree)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertFalse(output.exists())
        self.assert_ended(tree, branch)

    def lint_file(self, folder: Path, text: str, name: str = "code.txt") -> Path:
        source = self.root / name
        _ = source.write_text(text)
        file = folder / "tree" / name
        file.parent.mkdir(parents=True)
        _ = shutil.copy2(source, file)
        _ = (folder / "owner").write_text("2147483647")
        _ = (folder / "sent.json").write_text(json.dumps({name: fix_return.file_stat(source)}))
        return file

    def test_finish_removes_saved_lint_copies(self) -> None:
        tree, branch, output = self.landed_with_output()
        current = (tree / "code.txt").read_text()
        package = output / "package"
        cases = ("unchanged", "current", "history", "untouched", "partial", "removal", "deleted")
        for case in cases:
            with self.subTest(case=case):
                folder = package / f"verify-lint-copy-{case}"
                name = "gone.txt" if case == "deleted" else "code.txt"
                file = self.lint_file(folder, current if case == "unchanged" else "old private text", name)
                if case == "current":
                    _ = file.write_text(current)
                elif case == "history":
                    _ = file.write_text("base\n")
                elif case == "partial":
                    (folder / "sent.json").unlink()
                    _ = file.write_text("unfinished copy")
                elif case == "removal":
                    # An earlier removal stopped after it deleted the list and the source tree.
                    (folder / "sent.json").unlink()
                    shutil.rmtree(folder / "tree")
                elif case == "deleted":
                    file.unlink()

        result = self.finish_worktree(tree)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for case in cases:
            with self.subTest(case=case):
                folder = package / f"verify-lint-copy-{case}"
                self.assertIn(f"removed {folder}: lint copy", result.stdout.splitlines())
        self.assertFalse(os.path.lexists(output))
        self.assertFalse(os.path.lexists(tree))
        self.assert_ended(tree, branch)

    def test_finish_removes_a_lint_copy_after_a_stopped_removal(self) -> None:
        tree, branch, output = self.landed_with_output()
        folder = output / "package/verify-lint-copy"
        _ = self.lint_file(folder, "old private text")

        def stop(path: Path) -> None:
            # Python removes the files of a folder before its child folders.
            for entry in path.iterdir():
                if entry.is_file():
                    entry.unlink()
            raise OSError("stopped")

        with patch.object(shutil, "rmtree", stop):
            result = self.finish_worktree(tree)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"{tree} kept: the lint copy {folder} could not be removed: stopped\n")
        self.assertTrue(folder.is_dir())

        retry = self.finish_worktree(tree)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertFalse(output.exists())
        self.assert_ended(tree, branch)

    def test_finish_keeps_a_lint_copy_with_a_file_in_place_of_its_source_tree(self) -> None:
        tree, _, output = self.landed_with_output()
        folder = output / "package/verify-lint-copy"
        file = self.lint_file(folder, "unchanged")
        (folder / "sent.json").unlink()
        file.unlink()
        file.parent.rmdir()
        _ = file.parent.write_text("unique text")
        result = self.finish_worktree(tree)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout,
                         f"{tree} kept: the lint copy {folder} cannot be read: the lint copy has no real source tree\n")
        self.assertEqual(file.parent.read_text(), "unique text")

    def test_finish_keeps_all_lint_copies_when_one_must_stay(self) -> None:
        tree, _, output = self.landed_with_output()
        package = output / "package"
        saved = self.lint_file(package / ".verify-lint-copy-first", "untouched")
        before = self.repository_state()
        unsaved = "holds changes that are in no other place: "
        unreadable = "cannot be read: "
        for case in ("changed", "time", "deleted", "live", "unreadable", "damaged", "legacy", "beside", "late", "git"):
            with self.subTest(case=case), ExitStack() as stack:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=package, prefix="verify-lint-copy-")))
                file = self.lint_file(folder, "original")
                sent = folder / "sent.json"
                owner = folder / "owner"
                reason = unsaved + "code.txt"
                if case == "changed":
                    _ = file.write_text("unique fix")
                    _ = (file.parent / "new.txt").write_text("new file")
                    reason += ", new.txt"
                elif case == "time":
                    # The fix keeps the size and sets the modification time back.
                    modified = file.stat().st_mtime_ns
                    _ = file.write_text("the  fix")
                    os.utime(file, ns=(modified, modified))
                    # Set the list time before the fix, also on a file system with coarse times.
                    os.utime(sent, ns=(modified - 1, modified - 1))
                elif case == "deleted":
                    file.unlink()
                elif case == "live":
                    _ = owner.write_text(str(os.getpid()))
                    reason = f"is in use: its process {os.getpid()} runs"
                elif case == "unreadable":
                    _ = file.write_text("unique fix")
                    reason = unreadable + f"[Errno 13] Permission denied: '{file}'"
                elif case == "damaged":
                    _ = sent.write_text("[]")
                    reason = unreadable + "the lint copy snapshot is invalid"
                elif case == "legacy":
                    sent.unlink()
                    owner.unlink()
                elif case == "beside":
                    _ = (folder / "fix.patch").write_text("unique fix")
                    reason = unsaved + "fix.patch"
                elif case == "late":
                    def release(*_arguments: object, **_options: object) -> list[str]:
                        _ = file.write_text("late fix")
                        return []

                    _ = stack.enter_context(patch.object(phase_reservation, "release_before_removal", release))
                elif case == "git":
                    _ = file.write_text("base\n")
                    git = shutil.which("git")
                    assert git is not None
                    wrapper = self.root / "unconfigured/git"
                    _ = wrapper.write_text(
                        '#!/bin/sh\ncase " $* " in *" log "*) echo "history failed" >&2; exit 1;; esac\n'
                        + f'exec {shlex.quote(git)} "$@"\n')
                    wrapper.chmod(0o755)
                    _ = stack.callback(wrapper.unlink)
                    reason = unreadable + "history failed"

                expected = {path: path.read_bytes() for path in package.rglob("*") if path.is_file()}
                if case == "late":
                    expected[file] = b"late fix"
                if case == "unreadable":
                    file.chmod(0)
                result = self.finish_worktree(tree)
                if case == "unreadable":
                    file.chmod(0o600)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"{tree} kept: the lint copy {folder} {reason}\n")
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(saved.read_text(), "untouched")
                self.assertTrue(file.parent.is_dir())
                self.assertEqual({path: path.read_bytes() for path in package.rglob("*") if path.is_file()}, expected)
                self.assertEqual((output / ".rustc_info.json").read_text(), "build output")

    def test_discard_and_timed_cleanup_keep_a_saved_lint_copy(self) -> None:
        tree, _, output = self.landed_with_output()
        file = self.lint_file(output / "package/verify-lint-copy", "unchanged")
        before = self.repository_state()
        for mode in ("discard", "timed"):
            with self.subTest(mode=mode):
                if mode == "discard":
                    result = self.finish_worktree(tree, discard=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, f"{tree} kept: {finished_output.LINT_COPY_REASON}\n")
                else:
                    with patch.dict(os.environ, self.environment, clear=True), patch.object(
                            checkout_safety, "process_directories", return_value=checkout_safety.ProcessDirectoriesRead(())):
                        kept = finished_worktrees.finish(tree, accept_equal_changes=False,
                                                         recheck=Mock(spec=finished_worktrees.RemovalRecheck))
                    self.assertEqual(kept, worktrees.Kept(tree, finished_output.LINT_COPY_REASON))
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(file.read_text(), "unchanged")

    def test_finish_removes_nothing_when_a_lint_copy_is_in_the_worktree_or_its_output(self) -> None:
        tree, branch, output = self.landed_with_output()
        saved = self.record_path(tree).read_bytes()
        before = self.repository_state()
        # A checkout can hold its output in a real target folder. Without discard, that ignored folder keeps it.
        (tree / "target").unlink()
        for folder, discard in ((tree, False), (tree, True), (output, False), (output, True),
                                (tree / "target/alt/target", True)):
            with self.subTest(folder=folder, discard=discard):
                # Git status shows no empty folder.
                copy = folder / "package/verify-lint-copy"
                copy.mkdir(parents=True)
                result = self.finish_worktree(tree, discard=discard)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                reason = finished_output.LINT_COPY_REASON
                if folder == output and not discard:
                    reason = f"the lint copy {copy} cannot be read: [Errno 2] No such file or directory: '{copy / 'tree'}'"
                self.assertEqual(result.stdout, f"{tree} kept: {reason}\n")
                self.assertTrue(copy.is_dir())
                self.assertEqual(self.record_path(tree).read_bytes(), saved)
                self.assertEqual(self.repository_state(), before)
                for repository in (self.repository, self.origin):
                    _ = self.git(repository, "rev-parse", "--verify", f"refs/heads/{branch}")
                copy.rmdir()

    def test_end_landed_keeps_the_record_and_branches_until_finish_removes_output(self) -> None:
        tree, branch, output = self.landed_with_output()
        _ = self.git(self.repository, "worktree", "remove", str(tree))
        saved = self.record_path(tree).read_bytes()
        ref = f"refs/heads/{branch}"
        tip = self.git(self.repository, "rev-parse", ref)

        self.assertEqual(self.finish_landed(), [{"kind": "Kept", "path": str(tree),
                                                "detail": f"{output} stays: run worktrees.py finish {shlex.quote(str(tree))}"}])
        self.assertEqual(self.record_path(tree).read_bytes(), saved)
        self.assertEqual((output / ".rustc_info.json").read_text(), "build output")
        for repo in (self.repository, self.origin):
            self.assertEqual(self.git(repo, "rev-parse", ref), tip)

    def test_finish_removes_only_finished_output_without_a_record(self) -> None:
        tree, _branch, output = self.landed_with_output()
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        for path in (unrelated, output):
            refused = self.finish_worktree(path)
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn(f"{path} kept: the worktree has no record from worktrees.py make", refused.stdout)
            self.assertTrue(path.is_dir())

        _ = self.git(self.repository, "worktree", "remove", str(tree))
        self.record_path(tree).unlink()
        alias = self.root / "alias"
        alias.symlink_to(output)
        self.assertEqual(self.finish_worktree(alias).returncode, 1)
        with patch.object(finished_output, "remove_finished_output", return_value=removal_guard.Kept("busy")):
            busy = self.finish_worktree(output)
        self.assertEqual(busy.returncode, 1, busy.stdout + busy.stderr)
        self.assertIn(f"{output} kept: the checkout is removed; its build output stays: busy", busy.stdout)
        self.assertTrue((output / ".rustc_info.json").is_file())

        result = self.finish_worktree(output)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"finished {output}: removed the build output\n")
        self.assertFalse(output.exists())
        self.assertTrue(unrelated.is_dir())

    def test_finish_keeps_a_gate_checkout_and_a_checkout_whose_lock_is_held(self) -> None:
        for case in ("gate", "locked"):
            with self.subTest(case=case):
                if case != "gate":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / case
                self.make(tree, case)
                _ = self.on_main(tree, case)
                with ExitStack() as held:
                    if case == "gate":
                        git_dir = Path(self.git(tree, "rev-parse", "--absolute-git-dir"))
                        _ = (git_dir / worktrees.CHECKPOINT_GATE_OWNER).write_text("owner\n")
                        reason = finished_worktrees.WorktreeKeepReason.MERGE_GATE.value
                    else:
                        lock = held.enter_context((tree.parent / f"{case}.lock").open("a"))
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        reason = finished_worktrees.WorktreeKeepReason.LOCK_HELD.value
                    before = self.repository_state()

                    result = self.finish_worktree(tree)

                self.assertEqual((result.returncode, result.stdout), (1, f"{tree} kept: {reason}\n"), result.stderr)
                self.assertEqual(self.repository_state(), before)
                self.assertTrue(tree.is_dir())

    def test_finish_keeps_a_worktree_that_is_not_finished(self) -> None:
        for case in ("uncommitted", "pushed", "local", "in-use"):
            with self.subTest(case=case):
                if case != "uncommitted":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / case
                self.make(tree, case)
                if case in ("uncommitted", "in-use"):
                    _ = self.on_main(tree, case)
                tip = self.commit(tree, "work.txt", "work\n") if case in ("pushed", "local") else ""
                if case == "pushed":
                    self.publish(tree, case)
                if case == "uncommitted":
                    _ = (tree / "notes.txt").write_text("unsaved\n")
                before = self.repository_state()

                with (patch.object(finished_worktrees, "program_name", return_value="vim"),
                      patch.object(finished_worktrees, "session_processes", return_value=set())):
                    result = self.finish_worktree(tree, directories=(tree / "src",) if case == "in-use" else ())

                expected = {
                    "uncommitted": (4, f"{tree} kept: dirty worktree: ?? notes.txt. The producer and the showrunner decide; "
                                       + "finish --discard drops the work and both branches."),
                    "pushed": (3, f"{tree} kept: the branch is on origin and not on main: "
                                  + f"{case}: work has not reached main (local, origin): {tip}. {NO_HOLDER_LINE}"),
                    "local": (1, f"{tree} kept: {case}: work has not reached main (local): {tip}"),
                    "in-use": (1, f"{tree} kept: a process works in the checkout: vim (pid 42) in {tree / 'src'}"),
                }[case]
                # The fixture staff record holds no kept-branches duty, so the line names the showrunner and the cause.
                self.assertEqual((result.returncode, result.stdout.removesuffix("\n")), expected, result.stderr)
                self.assertEqual(self.repository_state(), before)
                self.assertTrue(tree.is_dir())

    def test_finish_ends_a_clean_checkout_on_main_whose_branch_changed_after_make(self) -> None:
        for case, land, discard in (("landed", self.on_main, False), ("discard", self.on_main, True),
                                    ("picked", self.picked_on_main, False)):
            with self.subTest(case=case):
                if case != "landed":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / "renamed"
                self.make(tree, "renamed")
                recorded = self.git(self.repository, "rev-parse", "refs/heads/renamed").strip()
                _ = self.git(tree, "switch", "-c", "renamed-real")
                _ = land(tree, "renamed-real")
                tip = self.git(tree, "rev-parse", "HEAD").strip()
                saved = (f"refs/rescue/discarded/renamed-real/{tip[:12]}: git push origin {tip}:refs/heads/renamed-real\n"
                         if discard else "")

                result = self.finish_worktree(tree, discard=discard)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"{tree}: HEAD is on branch renamed-real, not the recorded branch "
                                                + "renamed; the record now names renamed-real, and branch renamed stays\n"
                                                + f"finished {tree}: removed the checkout, its build output and "
                                                + f"branch renamed-real here and on origin\n{saved}")
                self.assert_ended(tree, "renamed-real")
                self.assertEqual(self.git(self.repository, "rev-parse", "refs/heads/renamed").strip(), recorded)

    def test_finish_keeps_equal_changes_with_more_work_at_the_push_url_and_names_only_that_tip(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "picked"
        self.make(tree, "picked")
        picked = self.picked_on_main(tree, "picked")
        push_origin = self.root / "push.git"
        _ = self.git(self.root, "init", "--bare", str(push_origin))
        more = self.commit(tree, "more.txt", "more\n")
        _ = self.git(tree, "push", str(push_origin), "picked")
        _ = self.git(tree, "reset", "--hard", picked)
        _ = self.git(self.repository, "remote", "set-url", "--push", "origin", str(push_origin))
        before = self.repository_state()

        result = self.finish_worktree(tree)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"picked: work has not reached main (push URL): {more}", result.stdout)
        self.assertEqual(self.repository_state(), before)
        self.assertTrue(tree.is_dir())

    def test_finish_keeps_a_checkout_whose_changed_branch_is_not_on_main(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-real")
        tip = self.commit(tree, "work.txt", "work\n")
        before = self.repository_state()

        result = self.finish_worktree(tree)

        self.assertEqual((result.returncode, result.stdout),
                         (1, f"{tree} kept: HEAD is refs/heads/renamed-real, not the recorded branch renamed: "
                             + f"renamed-real: work has not reached main (local): {tip}\n"), result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertTrue(tree.is_dir())

    def test_finish_discard_refuses_an_unrelated_branch_off_main(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        self.publish(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "unrelated")
        _ = self.commit(tree, "work.txt", "work\n")
        self.publish(tree, "unrelated")
        before = self.repository_state()

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("HEAD is refs/heads/unrelated; expected refs/heads/renamed", result.stdout)
        self.assertEqual(self.repository_state(), before)
        self.assertFalse((self.state / worktrees.DISCARD_LOG).exists())

    def test_finish_discard_ends_a_round_branch_from_origin_main_and_keeps_the_recorded_tip(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        recorded = self.commit(tree, "original.txt", "original\n")
        self.publish(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1", "origin/main")
        _ = self.commit(tree, "other.txt", "other\n")
        self.publish(tree, "renamed-r1")

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_ended(tree, "renamed-r1")
        self.assertEqual(self.git(self.repository, "rev-parse", "refs/heads/renamed"), recorded)

    def test_finish_keeps_the_record_when_another_worktree_uses_the_round_branch(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        _ = self.on_main(tree, "renamed-r1")
        peer = self.trees / "peer"
        _ = self.git(self.repository, "worktree", "add", "--force", str(peer), "renamed-r1")
        before = self.repository_state()
        revision = self.record_path(tree).stat().st_mtime_ns

        for discard in (False, True):
            with self.subTest(discard=discard):
                result = self.finish_worktree(tree, discard=discard)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"Git registers branch renamed-r1 at {peer}", result.stdout)
                self.assertNotIn("the record now names", result.stdout)
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(self.record_path(tree).stat().st_mtime_ns, revision)

    def test_finish_refuses_a_round_branch_in_another_repository_before_adoption(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(self.repository, "worktree", "move", str(tree), str(self.trees / "original"))
        _ = self.git(self.root, "clone", "-b", "main", str(self.origin), str(tree))
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        before = self.repository_state()
        revision = self.record_path(tree).stat().st_mtime_ns

        for discard in (False, True):
            with self.subTest(discard=discard):
                result = self.finish_worktree(tree, discard=discard)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("the worktree belongs to a different repository", result.stdout)
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(self.record_path(tree).stat().st_mtime_ns, revision)

    def test_finish_discard_requires_a_direct_switch_from_the_recorded_branch(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        self.publish(tree, "renamed")
        _ = self.git(self.repository, "branch", "renamed-x", "main")
        _ = self.git(tree, "switch", "-c", "other")
        _ = self.git(tree, "switch", "renamed-x")
        _ = self.commit(tree, "other.txt", "other\n")
        self.publish(tree, "renamed-x")
        before = self.repository_state()

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("HEAD is refs/heads/renamed-x; expected refs/heads/renamed", result.stdout)
        self.assertEqual(self.repository_state(), before)

    def test_finish_discard_keeps_a_round_branch_ahead_on_origin(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        self.publish(tree, "renamed-r1")
        local = self.git(tree, "rev-parse", "HEAD")
        writer = self.root / "writer"
        _ = self.git(self.root, "clone", "--branch", "renamed-r1", str(self.origin), str(writer))
        tip = self.commit(writer, "remote.txt", "remote\n")
        self.publish(writer, "renamed-r1")

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Kept origin/renamed-r1 because the local branch did not contain the origin tip", result.stdout)
        hidden, _, command = result.stdout.splitlines()[-1].partition(": ")
        self.assertEqual((hidden, command), (f"refs/rescue/discarded/renamed-r1/{local[:12]}", f"git branch renamed-r1 {local}"))
        self.assertEqual(self.git(self.repository, "rev-parse", hidden), local)
        self.assertFalse(tree.exists())
        self.assertFalse(self.record_path(tree).exists())
        self.assertNotIn("refs/heads/renamed-r1 ", self.repository_state().branches)
        self.assertEqual(self.git(self.origin, "rev-parse", "refs/heads/renamed-r1"), tip)

    def test_finish_discard_restores_the_record_when_git_locks_the_checkout(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        _ = self.git(self.repository, "worktree", "lock", str(tree))
        before = self.repository_state()

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("git worktree remove:", result.stdout)
        self.assertNotIn("the record now names", result.stdout)
        self.assertEqual(self.repository_state(), before)

    def test_finish_discard_ends_a_changed_branch_off_main_and_keeps_the_recorded_branch(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        self.publish(tree, "renamed")
        recorded = self.git(tree, "rev-parse", "HEAD").strip()
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        origin = self.commit(tree, "work.txt", "first\n")
        self.publish(tree, "renamed-r1")
        local = self.commit(tree, "work.txt", "second\n")

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the record now names renamed-r1, and branch renamed stays", result.stdout)
        self.assert_ended(tree, "renamed-r1")
        for repo in (self.repository, self.origin):
            self.assertEqual(self.git(repo, "rev-parse", "refs/heads/renamed").strip(), recorded)
        log = self.state / worktrees.DISCARD_LOG
        self.assertRegex(log.read_text(), rf"(?m)^\S+ branch=renamed-r1 local={local} origin={origin}$")

    def test_finish_discard_keeps_a_dirty_checkout_on_a_changed_branch(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        _ = (tree / "notes.txt").write_text("unsaved\n")
        before = self.repository_state()

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("HEAD is refs/heads/renamed-r1; expected refs/heads/renamed", result.stdout)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual((tree / "notes.txt").read_text(), "unsaved\n")
        self.assertFalse((self.state / worktrees.DISCARD_LOG).exists())

    def test_finish_discard_keeps_a_changed_branch_off_main_with_a_settings_template_copy(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "renamed"
        self.make(tree, "renamed")
        _ = self.git(tree, "switch", "-c", "renamed-r1")
        _ = self.commit(tree, "work.txt", "work\n")
        self.publish(tree, "renamed-r1")
        copy = copy_settings_template(self.home / ".claude", tree, self.git)
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(settings_template.template_copies(tree), (settings_template.SETTINGS_FILE,))
        before = self.repository_state()

        result = self.finish_worktree(tree, discard=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("HEAD is refs/heads/renamed-r1; expected refs/heads/renamed", result.stdout)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(copy.read_text(), "template\n")
        self.assertFalse((self.state / worktrees.DISCARD_LOG).exists())

    def test_finish_gives_the_uncommitted_work_exit_when_the_settings_file_changes_in_the_release(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "late"
        self.make(tree, "late")
        _ = self.on_main(tree, "late")
        copy = copy_settings_template(self.home / ".claude", tree, self.git)
        before = self.repository_state()

        def release(*_arguments: object, **_options: object) -> list[str]:
            _ = copy.write_text("changed\n")
            return []

        with patch.object(phase_reservation, "release_before_removal", release):
            result = self.finish_worktree(tree)

        self.assertEqual(result.returncode, finished_worktrees.FinishExit.UNCOMMITTED_WORK.value,
                         result.stdout + result.stderr)
        self.assertIn(f"ignored files that only the worktree holds: {settings_template.SETTINGS_FILE}", result.stdout)
        self.assertEqual(self.repository_state(), before)
        self.assertEqual(copy.read_text(), "changed\n")

    def test_finish_discard_drops_the_work_and_both_branches(self) -> None:
        for case in ("uncommitted", "pushed"):
            with self.subTest(case=case):
                if case != "uncommitted":
                    self.setUp()
                _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.trees}\n")
                tree = self.trees / case
                self.make(tree, case)
                if case == "uncommitted":
                    _ = self.on_main(tree, case)
                else:
                    _ = self.commit(tree, "work.txt", "work\n")
                    self.publish(tree, case)
                _ = (tree / "notes.txt").write_text("unsaved\n")

                local = self.git(tree, "rev-parse", "HEAD").strip()
                origin = self.git(tree, "ls-remote", "origin", f"refs/heads/{case}").split("\t")[0] or "-"

                result = self.finish_worktree(tree, discard=True)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"finished {tree}: removed the checkout, its build output and "
                                                + f"branch {case} here and on origin\n"
                                                + f"refs/rescue/discarded/{case}/{local[:12]}: "
                                                + f"git push origin {local}:refs/heads/{case}\n")
                self.assert_ended(tree, case)
                log = Path(self.environment["WORKTREES_STATE_DIR"]) / worktrees.DISCARD_LOG
                self.assertRegex(log.read_text(encoding="utf-8"),
                                 rf"(?m)^\S+ branch={case} local={local} origin={origin}$")

    def unpushed_worktree(self, name: str) -> tuple[Path, str, str]:
        """A worktree whose origin branch lacks its last commit; return it with its local tip and origin tip."""
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / name
        self.make(tree, name)
        origin = self.commit(tree, "pushed.txt", "pushed\n")
        self.publish(tree, name)
        return tree, self.commit(tree, "work.txt", "work\n"), origin

    def test_finish_discard_saves_both_tips_and_prints_their_restore_commands(self) -> None:
        for removed in (False, True):
            with self.subTest(checkout_removed=removed):
                if removed:
                    self.setUp()
                tree, local, origin = self.unpushed_worktree("saved")
                if removed:
                    _ = self.git(self.repository, "worktree", "remove", str(tree))

                result = self.finish_worktree(tree, discard=True)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_ended(tree, "saved")
                for tip in (local, origin):
                    ref = f"refs/rescue/discarded/saved/{tip[:12]}"
                    self.assertEqual(self.git(self.repository, "rev-parse", ref), tip)
                    self.assertIn(f"{ref}: git push origin {tip}:refs/heads/saved\n", result.stdout)
                restore = result.stdout.partition(f"{local[:12]}: git ")[2].splitlines()[0]
                _ = self.git(self.repository, *restore.split())
                self.assertEqual(self.git(self.origin, "show", "refs/heads/saved:work.txt"), "work")

    def test_finish_discard_removes_nothing_when_a_tip_cannot_be_saved(self) -> None:
        for removed in (False, True):
            with self.subTest(checkout_removed=removed):
                if removed:
                    self.setUp()
                tree, local, origin = self.unpushed_worktree("unsaved")
                ref = f"refs/rescue/discarded/unsaved/{local[:12]}"
                _ = self.git(self.repository, "update-ref", ref, origin)
                if removed:
                    _ = self.git(self.repository, "worktree", "remove", str(tree))
                before = self.repository_state()

                result = self.finish_worktree(tree, discard=True)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"{tree} kept: {ref} does not hold {local}", result.stderr)
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(self.git(self.repository, "rev-parse", ref), origin)
                self.assertEqual((tree / "work.txt").exists(), not removed)
                self.assertFalse((self.state / worktrees.DISCARD_LOG).exists())

    def test_finish_discard_saves_a_reserved_commit_that_the_branch_lost(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        for absent in (True, False):
            with self.subTest(absent=absent):
                tree = self.trees / f"moved-{absent}".lower()
                self.make(tree, tree.name)
                lost = "2" * 40 if absent else self.commit(tree, "code.txt", "first\n")
                if not absent:
                    _ = self.git(tree, "reset", "--hard", "HEAD~1")
                kept = self.commit(tree, "code.txt", "second\n")
                _ = fixture_claim(tree, self.root / "unconfigured", "unit-home", protected=lost)

                result = self.finish_worktree(tree, discard=True)

                if absent:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"cannot save protected commit {lost}: the repository lacks commit {lost}", result.stdout)
                    self.assertEqual(self.git(tree, "rev-parse", "HEAD"), kept)
                    continue
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_ended(tree, tree.name)
                for tip in (lost, kept):
                    ref = f"refs/rescue/discarded/{tree.name}/{tip[:12]}"
                    self.assertEqual(self.git(self.repository, "rev-parse", ref), tip)
                    self.assertIn(f"{ref}: git push origin {tip}:refs/heads/{tree.name}\n", result.stdout)

    def test_finish_discard_keeps_a_worktree_in_use(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree = self.trees / "in-use"
        self.make(tree, "in-use")
        _ = (tree / "notes.txt").write_text("unsaved\n")
        before = self.repository_state()

        with (patch.object(finished_worktrees, "program_name", return_value="codex"),
              patch.object(finished_worktrees, "session_processes", return_value={42})):
            result = self.finish_worktree(tree, directories=(tree,), discard=True)

        expected = f"{tree} kept: a process works in the checkout: your own session (codex, pid 42) in {tree}\n"
        self.assertEqual((result.returncode, result.stdout), (1, expected),
                         result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertTrue((tree / "notes.txt").is_file())

    def test_landed_legacy_worktree_reports_only_its_checkout(self) -> None:
        # The old Cargo mirror keys are gone, so its output is no longer found or listed.
        tree, build = self.landed_cargo_worktree()
        file = build / "debug/deps/libportable-1234567890abcdef.rlib"
        file.parent.mkdir(parents=True)
        _ = file.write_text("build output")
        self.assertEqual(self.finish_landed(reviewed=(tree,)),
                         [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
        self.assertEqual(file.read_text(), "build output")
        self.assertTrue(tree.is_dir())
        self.assertFalse(scratch.cargo_removal_mark(tree).exists())

    def test_worktree_removal_keeps_unassigned_outputs(self) -> None:
        tree, default = self.landed_cargo_worktree()
        override = default.with_name("override")
        mark = scratch.cargo_removal_mark(tree)
        outside = self.root / "downloads"
        for directory in (default, override, outside):
            directory.mkdir()
            _ = (directory / "contents").write_text(directory.name)
        no_peers: list[str] = []
        scratch.atomic_record(mark, [
            {"workspace_root": str(tree), "target_directory": str(tree / "target"),
             "build_directory": str(directory), "other_checkouts": no_peers}
            for directory in (override, outside)
        ])

        self.assertEqual(self.finish_landed(), [{"kind": "Kept", "path": str(tree), "detail": "the checkout landed and requires manual review"}])
        self.assertEqual((default / "contents").read_text(), default.name)
        self.assertEqual((override / "contents").read_text(), "override")
        self.assertEqual((outside / "contents").read_text(), "downloads")
        self.assertTrue(mark.exists())
        self.assertTrue(tree.is_dir())

    def test_unlanded_commit_is_reported_and_preserves_all_items(self) -> None:
        for branch in ("unlanded", "origin-ahead", "origin-ahead-missing-locally"):
            with self.subTest(branch=branch):
                if branch != "unlanded":
                    self.setUp()
                tree = self.trees / branch
                self.make(tree, branch)
                checkpoint = self.commit(tree, "code.txt", "unlanded work\n")
                self.publish(tree, branch)
                if branch != "unlanded":
                    self.land(branch)
                    clone = self.root / branch
                    _ = self.git(self.root, "clone", "--branch", branch, str(self.origin), str(clone))
                    checkpoint = self.commit(clone, "origin.txt", "unlanded origin work\n")
                    self.publish(clone, branch)
                    if branch == "origin-ahead":
                        _ = self.git(self.repository, "fetch", "origin", branch)
                    else:
                        absent = self.command(self.repository, ["git", "cat-file", "-e", f"{checkpoint}^{{commit}}"])
                        self.assertNotEqual(absent.returncode, 0)
                before = self.repository_state()

                results = self.finish_landed()

                self.assertEqual([(row["kind"], row["path"]) for row in results], [("Kept", str(tree))])
                self.assertIn(checkpoint, results[0]["detail"])
                self.assertEqual(self.repository_state(), before)
                self.assertEqual((tree / "code.txt").read_text(), "unlanded work\n")
                cleanup = self.cleanup_result(tree)
                self.assertEqual(cleanup.returncode, 1, cleanup.stdout + cleanup.stderr)
                self.assertEqual(self.repository_state(), before)
                if branch != "unlanded":
                    self.assertEqual(results[0]["detail"], f"origin has commits that the local branch lacks: {checkpoint}")
                    self.assertEqual(cleanup.stdout.strip(), results[0]["detail"])
                else:
                    self.assertIn(checkpoint, cleanup.stdout)

    def test_cleanup_without_a_record_uses_the_origin_default_branch(self) -> None:
        for state in ("landed", "unlanded", "missing-default"):
            with self.subTest(state=state):
                if state != "landed":
                    self.setUp()
                tree, branch = self.trees / "unrecorded", "unrecorded"
                self.make(tree, branch)
                checkpoint = self.commit(tree, "code.txt", "unrecorded work\n")
                self.publish(tree, branch)
                self.record_path(tree).unlink()
                if state == "landed":
                    _ = self.git(self.repository, "push", "origin", f"{branch}:main")
                elif state == "missing-default":
                    _ = self.git(self.repository, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
                    _ = self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/missing-default")
                before = self.repository_state()

                result = self.cleanup_result(tree)

                expected = {"landed": 0, "unlanded": 1, "missing-default": 2}[state]
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertEqual(self.repository_state(), before)
                if state == "landed":
                    self.assertEqual(result.stdout.splitlines(), ["cleanup: all work is on the target branch"])
                elif state == "unlanded":
                    self.assertIn(checkpoint, result.stdout)
                else:
                    self.assertIn("origin default branch is missing", result.stderr)

    def test_dirty_and_staff_held_trees_preserve_all_items(self) -> None:
        for reason in ("dirty", "staff-held", "switched", "detached", "no-commit", "target-merge-only"):
            with self.subTest(reason=reason):
                tree = self.trees / reason
                self.make(tree, reason)
                if reason not in ("no-commit", "target-merge-only"):
                    _ = self.commit(tree, f"{reason}.txt", "landed work\n")
                    self.publish(tree, reason)
                    self.land(reason)
                if reason == "dirty":
                    _ = (tree / "code.txt").write_text("uncommitted work\n")
                elif reason == "staff-held":
                    staff_file = Path(self.environment["STAFF_FILE"])
                    record = cast(dict[str, object], json.loads(staff_file.read_text()))
                    rows = cast(list[dict[str, object]], record["rows"])
                    holder_id = str(uuid4())
                    rows.append({"id": holder_id, "current_session": holder_id, "kind": "unit",
                                 "name": "held-unit", "parent": rows[0]["id"],
                                 "worktree": {"machine": socket.gethostname().split(".", 1)[0],
                                              "path": str(tree), "state": "present"}})
                    _ = staff_file.write_text(json.dumps(record))
                elif reason == "switched":
                    _ = self.git(tree, "checkout", "-b", "replacement-branch")
                    _ = self.commit(tree, f"{reason}-work.txt", "unlanded replacement work\n")
                elif reason == "detached":
                    _ = self.git(tree, "checkout", "--detach")
                    _ = self.commit(tree, f"{reason}-work.txt", "unlanded replacement work\n")
                elif reason == "target-merge-only":
                    _ = self.commit(self.merge_tree, "target.txt", "new target work\n")
                    self.publish(self.merge_tree, "integration")
                    _ = self.git(tree, "fetch", "origin", "integration")
                    _ = self.git(tree, "merge", "--no-ff", "origin/integration", "-m", "Merge the target")
                before = self.repository_state()
                tip = self.git(tree, "rev-parse", "HEAD")

                results = self.finish_landed()

                selected = next(row for row in results if row["path"] == str(tree))
                self.assertEqual(selected["kind"], "Kept")
                self.assertTrue(selected["detail"], results)
                self.assertEqual(self.repository_state(), before)
                self.assertEqual(self.git(tree, "rev-parse", "HEAD"), tip)
                if reason == "no-commit":
                    self.assertEqual(selected["detail"], "no commit of its own")
                elif reason == "target-merge-only":
                    self.assertEqual(selected["detail"], "only merges of the target outside it")
                else:
                    self.assertEqual((tree / f"{reason}.txt").read_text(), "landed work\n")
                if reason == "dirty":
                    self.assertEqual((tree / "code.txt").read_text(), "uncommitted work\n")
                    cleanup = self.cleanup_result(tree)
                    self.assertEqual(cleanup.returncode, 1, cleanup.stdout + cleanup.stderr)
                    self.assertIn("dirty worktree", cleanup.stdout)
                    self.assertEqual(self.repository_state(), before)
                elif reason in ("switched", "detached"):
                    self.assertEqual((tree / f"{reason}-work.txt").read_text(), "unlanded replacement work\n")

    def test_landed_cleanup_waits_for_manual_removal_before_finishing_git_records(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.trees}\n")
        tree, branch = self.trees / "partial", "partial"
        self.make(tree, branch)
        tip = self.commit(tree, "code.txt", "landed work\n")
        self.publish(tree, branch)
        self.land(branch)
        record = self.record_path(tree).read_bytes()
        before = self.repository_state()
        self.assertEqual(self.finish_landed(reviewed=(tree,)),
                         [{"kind": "Kept", "path": str(tree),
                           "detail": "the checkout landed and requires manual review"}])
        self.assertEqual(self.record_path(tree).read_bytes(), record)
        self.assertEqual(self.repository_state(), before)

        _ = self.git(self.repository, "worktree", "remove", str(tree))
        removed = self.repository_state()
        self.assertEqual(self.finish_landed(),
                         [{"kind": "Kept", "path": str(tree),
                           "detail": f"{branch}: work has not reached main (local, origin): {tip}"}])
        self.assertEqual(self.repository_state(), removed)
        _ = self.git(self.merge_tree, "push", "origin", "integration:main")
        self.assertEqual(self.finish_landed(), [{"kind": "Ended", "path": str(tree), "detail": branch}])
        self.assert_ended(tree, branch)

    def test_absent_worktree_keeps_a_unit_branch_and_plan_only_commits(self) -> None:
        for case in ("parked unit", "remote unit", "plan-only", "push-only tip", "replacement record", "concurrent make"):
            with self.subTest(case=case):
                if case != "parked unit":
                    self.setUp()
                tree, branch = self.trees / "work", "work"
                self.make(tree, branch)
                tip = self.commit(tree, "code.txt", "landed work\n")
                self.publish(tree, branch)
                self.land(branch)
                _ = self.git(self.merge_tree, "push", "origin", "integration:main")
                if case in ("replacement record", "concurrent make"):
                    _ = self.git(self.repository, "worktree", "remove", str(tree))
                    self.check_worktree_change_before_cleanup(tree, branch, tip, reopen=case == "concurrent make")
                    continue
                push_origin: Path | None = None
                push_tip = ""
                if case == "parked unit":
                    with patch.dict(os.environ, self.environment, clear=True):
                        unit, = staff.snapshot().find(kind="unit")
                        parked = staff.RemovedWorktree(socket.gethostname().split(".", 1)[0],
                                                       self.root / "parked-unit", staff.ParkedBranch(branch))
                        _ = staff.set_worktree(unit.id, parked, expected=unit.worktree)
                    reason = "fixture-unit uses this unit branch"
                elif case == "remote unit":
                    from scripts.production.staff_test_support import private_publication_peer

                    unit_tree = self.root / "remote-unit"
                    remote_state = self.root / "remote-records"
                    _ = self.git(self.root, "clone", "-b", branch, str(self.origin), str(unit_tree))
                    _ = self.git(unit_tree, "switch", "-c", "different-branch")
                    with (patch.dict(os.environ, {**self.environment, "WORKTREES_STATE_DIR": str(remote_state)},
                                     clear=True), private_publication_peer(self.root)):
                        unit, = staff.snapshot().find(kind="unit")
                        _ = staff.set_worktree(unit.id, staff.PresentWorktree(remote.other_machine(), unit_tree),
                                               expected=unit.worktree)
                        worktrees.write_record(worktrees.new_record(unit_tree, branch, unit_tree, self.base,
                                                                   unit.name, "integration"))
                    bin_dir = self.root / "bin"
                    bin_dir.mkdir()
                    ssh = bin_dir / "ssh"
                    _ = ssh.write_text("#!/bin/sh\nexport WORKTREES_STATE_DIR=" + shlex.quote(str(remote_state))
                                       + '\nexec /bin/sh -c "$4"\n')
                    ssh.chmod(0o755)
                    self.environment["PATH"] = str(bin_dir) + os.pathsep + self.environment["PATH"]
                    reason = "fixture-unit uses this unit branch"
                elif case == "plan-only":
                    tip = self.commit(tree, "docs/plans/phase.md", "# Completed phase\n")
                    self.publish(tree, branch)
                    reason = f"{branch}: work has not reached main (local, origin): {tip}"
                else:
                    push_origin = self.root / "push.git"
                    _ = self.git(self.root, "init", "--bare", str(push_origin))
                    writer = self.root / "writer"
                    _ = self.git(self.root, "clone", "-b", branch, str(self.origin), str(writer))
                    push_tip = self.commit(writer, "push-only.txt", "Work only at the push URL.\n")
                    _ = self.git(writer, "push", str(push_origin), branch)
                    _ = self.git(self.origin, "update-ref", "-d", f"refs/heads/{branch}")
                    _ = self.git(self.repository, "remote", "set-url", "--push", "origin", str(push_origin))
                    reason = f"{branch}: work has not reached main (push URL): {push_tip}"
                _ = self.git(self.repository, "worktree", "remove", str(tree))
                before = self.repository_state()
                self.assertEqual(self.finish_landed(), [{"kind": "Kept", "path": str(tree), "detail": reason}])
                self.assertEqual(self.repository_state(), before)
                if push_origin is not None:
                    self.assertEqual(self.git(push_origin, "rev-parse", f"refs/heads/{branch}"), push_tip)



class CheckoutProcessTests(unittest.TestCase):
    def test_finish_prefers_the_nearest_agents_processes_and_counts_each_pid_once(self) -> None:
        tree = Path("/fixture")
        scan = checkout_safety.ProcessDirectoriesRead((
            checkout_safety.ProcessDirectory(11, tree / "other"),
            checkout_safety.ProcessDirectory(12, Path("/fixture (deleted)")),
            checkout_safety.ProcessDirectory(12, tree),
            checkout_safety.ProcessDirectory(13, tree / "one\ntwo"),
        ))
        for agent, expected in (
            ("codex", "your own session (my editor, pid 13) in /fixture/one two"),
            ("claude", "your own session (my editor, pid 13) in /fixture/one two"),
            ("shell", "a program (pid 11) in /fixture/other"),
        ):
            def arguments(pid: int) -> list[str]:
                if pid == 23 and agent != "shell":
                    return ["claude"]
                return [agent if pid == 22 else "sh"]

            with (self.subTest(agent=agent),
                  patch.object(checkout_safety, "process_directories", return_value=scan),
                  patch.object(process_start, "running_ancestor_starts", return_value={21: "1", 22: "1", 23: "1"}),
                  patch.object(pane_record, "process_arguments", side_effect=arguments),
                  patch.object(subprocess, "check_output", side_effect=["13 24\n24 22\n22 23\n11 23\n23 1\n", "my\neditor\n"]
                               if agent != "shell" else ProcessLookupError()) as ps):
                self.assertEqual(finished_worktrees.checkout_process_reason(tree),
                                 f"a process works in the checkout: {expected}, and 2 more")
                self.assertEqual(ps.call_count, 1 if agent == "shell" else 2)

    def test_finish_keeps_a_checkout_that_a_sealed_program_mounts(self) -> None:
        tree = Path("/fixture")
        scan = checkout_safety.ProcessDirectoriesRead(
            (checkout_safety.ProcessDirectory(11, Path("/box")),), sealed_folders=(tree / "home",))
        with patch.object(checkout_safety, "process_directories", return_value=scan):
            self.assertEqual(finished_worktrees.checkout_process_reason(tree), "a process works in the checkout")
            self.assertEqual(finished_worktrees.checkout_process_reason(Path("/other")), "")


class KeptBranchReceiverTests(unittest.TestCase):
    def test_the_line_names_the_holder_of_the_kept_branches_duty(self) -> None:
        holder = staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000b1"), "producer", "ada", staff.StaffRoot(),
                                current_session=staff.StaffId("00000000-0000-4000-8000-0000000000b2"),
                                duties=(staff.Duty.KEPT_BRANCHES,))
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))):
            self.assertEqual(finished_worktrees.kept_branch_receiver(), "Send this line to ada through the showrunner.")

    def test_with_no_holder_or_an_unreadable_record_the_line_names_the_cause_and_a_command(self) -> None:
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())):
            self.assertEqual(finished_worktrees.kept_branch_receiver(), NO_HOLDER_LINE)
        with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("natedev not reached\nsecond line")):
            self.assertEqual(finished_worktrees.kept_branch_receiver(),
                             "Send this line to the showrunner: the kept-branches holder is unknown: "
                             + "natedev not reached second line. Check it with: agents duty list")


class BranchKeepReasonTests(unittest.TestCase):
    def test_a_test_producer_launch_folder_keeps_no_branch(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, launch = root / "checkout", root / "launch"
            checkout.mkdir()
            launch.mkdir()
            _ = subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
            for kind in ("producer", "test_producer"):
                with self.subTest(kind=kind):
                    row = staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000c1"), kind, "ada",
                                         staff.StaffRoot(),
                                         current_session=staff.StaffId("00000000-0000-4000-8000-0000000000c2"),
                                         worktree=staff.PresentWorktree(remote.local_machine(), launch))
                    self.assertEqual(worktrees.branch_keep_reason(checkout, "feature", staff.StaffSnapshot((row,))), "")


if __name__ == "__main__":
    _ = unittest.main()
