"""Test local checkpoint records and seeding."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from scripts.agents import detached_runs
from scripts.agents.remote import local_machine
from scripts.lib import unit_runs
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import checkpoint_store, staff, stall_watch, stranded_checkpoints
from scripts.production.staff_test_support import StaffTestCase
from scripts.worktree import worktree_records, worktrees


class StrandedCheckpointTests(StaffTestCase):
    def git(self, repository: Path, *args: str) -> None:
        _ = subprocess.run(["git", "-C", str(repository), *args], capture_output=True, check=True,
                           timeout=TEST_HANG_GUARD_SECS)

    def history(self, name: str, unit: str, *events: Mapping[str, object]) -> Path:
        runs = self.root / "history" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        start = {"event_type": "run_started", unit_runs.OWNER_FIELD: unit}
        path = runs / f"{name}.jsonl"
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in (start, *events)))
        return path

    def event(self, phase: str, commit: str, at: int, event_id: str, repo: Path | None = None) -> dict[str, object]:
        event: dict[str, object] = {"event_type": "checkpoint", "phase_id": phase, "checkpoint_commit": commit,
                                    "timestamp_epoch": at, "event_id": event_id}
        if repo is not None:
            event["checkpoint_repository"] = str(repo)
        return event

    def seed(self, state: Path, *options: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "history"),
                                      "WORKTREES_STATE_DIR": str(self.root / "worktree-state"),
                                      "STALL_WATCH_STATE_DIR": str(state)}),
              patch.object(sys, "argv", ["stranded_checkpoints.py", "seed", *options]),
              redirect_stdout(output), redirect_stderr(errors)):
            status = stranded_checkpoints.main()
        return status, output.getvalue(), errors.getvalue()

    def unit(self, path: Path) -> staff.StaffRow:
        identity = staff.StaffId(path.name)
        return staff.StaffRow(identity, "unit", path.name, staff.StaffRoot(), current_session=identity,
                              worktree=staff.PresentWorktree(local_machine(), path))

    def checkout_with_origin(self) -> tuple[Path, str]:
        origin = self.root / "origin"
        checkout = self.root / "checkout"
        self.git(self.root, "init", "--bare", "-qb", "main", str(origin))
        self.git(self.root, "init", "-qb", "main", str(checkout))
        main = commit_repository(checkout, "Main", allow_empty=True)
        self.git(checkout, "remote", "add", "origin", "../origin")
        self.git(checkout, "push", "origin", "main")
        return checkout, main

    def test_published_branch_carries_checkpoints_until_main_has_them(self) -> None:
        checkout, main = self.checkout_with_origin()
        checkpoint = commit_repository(checkout, "Checkpoint", allow_empty=True)
        tip = commit_repository(checkout, "Group merge", allow_empty=True)
        self.git(checkout, "push", "origin", "HEAD:refs/heads/staging")
        other = commit_repository(checkout, "Outside the group", allow_empty=True)
        state = self.root / "watch"
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        runner = replace(self.unit(self.root / "show"), kind="showrunner")
        unit = replace(self.unit(self.root / "unit"), parent=staff.ReportsTo(runner.id))
        members = staff.StaffSnapshot((runner, unit))
        publisher = replace(self.unit(self.root / "publisher"), kind="showrunner")
        production = Mock(checkout=checkout, merge_branch="staging")
        parent_production = Mock(checkout=checkout, merge_branch="main")

        time_left = stranded_checkpoints.time_left
        expire_next = False
        publisher_reads = 0
        expire_at = 0

        def remaining_time(deadline: float) -> float:
            nonlocal expire_next
            if expire_next:
                expire_next = False
                raise TimeoutError("checkpoint deadline expired")
            return time_left(deadline)

        def destination(owner: staff.StaffRow, **_options: object) -> Mock:
            nonlocal publisher_reads, expire_next
            if owner.id != publisher.id:
                return parent_production
            publisher_reads += 1
            expire_next = publisher_reads == expire_at
            return production

        self.git(checkout, "update-ref", "refs/remotes/origin/staging", main)
        with (patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}),
              patch.object(stall_watch, "STATE_DIR", state),
              patch.object(stranded_checkpoints, "time_left", side_effect=remaining_time),
              patch.object(staff, "snapshot", return_value=members) as snapshot,
              patch.object(stall_watch, "read_production", return_value=production) as read,
              patch.object(detached_runs, "unit_gate_activity", return_value=detached_runs.GateActivity())):
            for commit in (checkpoint, other):
                record = checkpoint_store.Checkpoint("unit", "phase", commit, 1, checkout, commit)
                self.assertTrue(checkpoint_store.save(state, record))
            for now, expected, remaining in ((600, [], [checkpoint, other]), (660, [other], [checkpoint, other]),
                                             (720, [other], [checkpoint, other]), (780, [], [checkpoint, other]),
                                             (840, [], [checkpoint, other]), (900, [], [checkpoint, other]),
                                             (960, [checkpoint, other], [checkpoint, other]), (1020, [other], [other]),
                                             (1080, [], [other])):
                with self.subTest(now=now):
                    publisher_reads = 0
                    # The first read precedes repository lookup. The second precedes fetch.
                    expire_at = {780: 1, 840: 2}.get(now, 0)
                    if expire_at:
                        # Check the outside commit first. Then staging must carry the other commit.
                        path = checkpoint_store.checkpoint_path(state, "unit", "phase", checkpoint)
                        _ = (state / "checkpoint.cursor").write_text(path.name)
                    if now == 720:
                        snapshot.return_value = staff.StaffSnapshot((runner, unit, publisher))
                        read.side_effect = destination
                    if now == 900:
                        self.git(checkout, "remote", "set-url", "origin", "../unavailable")
                    if now == 960:
                        self.git(checkout, "remote", "set-url", "origin", "../origin")
                        self.git(self.root / "origin", "update-ref", "-d", "refs/heads/staging")
                        self.git(checkout, "update-ref", "refs/remotes/origin/staging", tip)
                    if now == 1020:
                        self.git(self.root / "origin", "update-ref", "refs/heads/staging", tip)
                        self.git(checkout, "push", "origin", f"{tip}:main")
                        self.git(checkout, "update-ref", stranded_checkpoints.MAIN_REF, main)
                    if now == 1080:
                        snapshot.side_effect = OSError("staff unavailable")
                    with redirect_stderr(io.StringIO()) as errors:
                        deliveries = stall_watch.checkpoint_deliveries(
                            now, 1, deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
                    if expire_at:
                        self.assertEqual(errors.getvalue(), "")
                        self.assertEqual(publisher_reads, 3 if now == 780 else 2)
                    if now == 900:
                        self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                        self.assertIn("unavailable", errors.getvalue())
                    self.assertCountEqual([item.commit for item in deliveries], expected)
                    records, problems = checkpoint_store.read_all(state)
                    self.assertEqual(problems, [])
                    self.assertCountEqual([item.commit for item in records], remaining)

    def test_legacy_checkpoint_loads_without_gate_fields(self) -> None:
        state = self.root / "stall-watch"
        record = checkpoint_store.Checkpoint("unit-one", "delivery", "a" * 40, 100, self.root, "old-event",
                                             seen_tick=2, reported=250)
        path = checkpoint_store.checkpoint_path(state, record.unit_id, record.phase, record.commit)
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps({"unit_id": record.unit_id, "phase": record.phase, "commit": record.commit,
                                        "time": record.time, "repository": str(record.repository),
                                        "event_id": record.event_id, "seen_tick": 2, "reported": 250}),
                            encoding="utf-8")
        self.assertEqual(checkpoint_store.read_all(state), ([record], []))

    def test_seed_creates_only_absent_files_from_local_histories(self) -> None:
        state = self.root / "stall-watch"
        checkout = self.root / "recorded-repository"
        self.git(self.root, "init", "-qb", "main", str(checkout))
        main = commit_repository(checkout, "Main", allow_empty=True)
        self.git(checkout, "update-ref", "refs/remotes/origin/main", main)
        self.git(checkout, "switch", "-qc", "work")
        repo = checkout / ".git"
        member = self.unit(checkout)
        unit = member.id
        commit = commit_repository(checkout, "First", allow_empty=True)
        second = commit_repository(checkout, "Second", allow_empty=True)
        self.git(checkout, "switch", "-qc", "discarded")
        voided = commit_repository(checkout, "Voided", allow_empty=True)
        dropped = commit_repository(checkout, "Dropped", allow_empty=True)
        self.git(checkout, "switch", "work")
        checkpoint = checkpoint_store.Checkpoint(unit, "6", commit, 100, repo, "first", reported=250)
        self.assertTrue(checkpoint_store.save(state, checkpoint))
        kept = checkpoint_store.checkpoint_path(state, unit, "6", commit)
        old_content = kept.read_bytes()
        old_mtime = kept.stat().st_mtime_ns

        _ = self.history("one", unit, self.event("6", commit, 100, "first", repo),
                         self.event("6", second, 110, "second", repo), self.event("6", voided, 120, "voided", repo),
                         {"event_type": "checkpoint_voided", "voided_event_id": "voided"},
                         self.event("8", dropped, 130, "dropped", repo))
        _ = self.history("two", unit, {"event_type": "phase_dropped", "phase_id": "8", "timestamp_epoch": 140})
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            self.assertEqual(self.seed(state), (0, "Created 1 checkpoint files.\n", ""))
            self.assertEqual(self.seed(state), (0, "Created 0 checkpoint files.\n", ""))
        records, problems = checkpoint_store.read_all(state)
        self.assertEqual(problems, [])
        self.assertCountEqual(records, [checkpoint, checkpoint_store.Checkpoint(unit, "6", second, 110, repo, "second")])
        self.assertEqual((kept.read_bytes(), kept.stat().st_mtime_ns), (old_content, old_mtime))

    def test_seed_ignores_unchecked_branches_and_origin_refs(self) -> None:
        origin = self.root / "origin"
        checkout, main = self.checkout_with_origin()
        self.git(checkout, "switch", "-qc", "work-r1")
        old_round = commit_repository(checkout, "Old round", allow_empty=True)
        self.git(checkout, "push", "origin", "work-r1")
        self.git(checkout, "switch", "--detach", main)
        published = commit_repository(checkout, "Published tip", allow_empty=True)
        self.git(checkout, "push", "origin", "HEAD:refs/heads/work-r2")
        self.git(checkout, "branch", "-D", "main")
        self.git(checkout, "switch", "-qc", "obsolete", main)
        obsolete = commit_repository(checkout, "Obsolete", allow_empty=True)
        self.git(checkout, "push", "origin", "obsolete")
        self.git(origin, "branch", "-D", "obsolete")
        self.git(checkout, "switch", "--detach", main)
        dangling = commit_repository(checkout, "Dangling", allow_empty=True)
        self.git(checkout, "switch", "-qc", "work-r2", main)
        active = commit_repository(checkout, "Active", allow_empty=True)
        identity = staff.StaffId("active-unit")
        member = staff.StaffRow(identity, "unit", "active-unit", staff.StaffRoot(), current_session=identity,
                                worktree=staff.PresentWorktree(local_machine(), checkout))
        removed = self.root / "removed"
        self.git(checkout, "worktree", "add", str(removed), "obsolete")
        shutil.rmtree(removed)
        removed_id = staff.StaffId("removed-unit")
        stale = staff.StaffRow(removed_id, "unit", "removed-unit", staff.StaffRoot(), current_session=removed_id,
                               worktree=staff.PresentWorktree(local_machine(), removed))
        repo = checkout / ".git"
        commits = {"main": main, "published": published, "old-round": old_round, "obsolete": obsolete,
                   "dangling": dangling, "active": active, "published-again": published, "pruned": "1" * 40}
        _ = self.history("run", member.id, *(self.event(str(index), commit, 100, name, repo)
                                            for index, (name, commit) in enumerate(commits.items())))
        state = self.root / "stall-watch"
        with (staff.supplied_snapshot(staff.StaffSnapshot((member, stale))),
              patch.object(subprocess, "run", wraps=subprocess.run) as git):
            self.assertEqual(self.seed(state), (0, "Created 1 checkpoint files.\n", ""))
        commands = [cast(list[str], call.args[0])[3:] for call in git.call_args_list]
        self.assertNotIn("fetch", [cmd[0] for cmd in commands])
        records, problems = checkpoint_store.read_all(state)
        self.assertEqual(problems, [])
        self.assertEqual([record.event_id for record in records], ["active"])

    def test_seed_requires_the_newest_checkpoint_to_be_the_branch_head(self) -> None:
        checkout, _ = self.checkout_with_origin()
        self.git(checkout, "switch", "-qc", "work")
        ancestor = commit_repository(checkout, "Older commit", allow_empty=True)
        head = commit_repository(checkout, "Head commit", allow_empty=True)
        member = self.unit(checkout)
        repository = checkout / ".git"
        _ = self.history("a-newer-run", member.id, self.event("1", head, 200, "newest-head", repository),
                         self.event("2", ancestor, 210, "newest-ancestor", repository),
                         self.event("3", head, 220, "newest-missing", self.root / "removed"))
        _ = self.history("z-older-run", member.id, self.event("1", ancestor, 100, "older-ancestor", repository),
                         self.event("2", head, 110, "older-head", repository),
                         self.event("3", head, 120, "older-available", repository))
        state = self.root / "stall-watch"
        summary = "Skipped 1 checkpoints of finished runs.\n"
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            self.assertEqual(self.seed(state, "--dry-run"),
                             (0, summary + f"Would create 1 checkpoint files.\n{member.id}\t1\t{head}\twork\n", ""))
            self.assertEqual(self.seed(state), (0, summary + "Created 1 checkpoint files.\n", ""))
            self.git(checkout, "update-ref", "refs/remotes/origin/main", head)
            self.assertEqual(self.seed(self.root / "merged-state"), (0, summary + "Created 0 checkpoint files.\n", ""))
        records, problems = checkpoint_store.read_all(state)
        self.assertEqual(problems, [])
        self.assertEqual([(record.phase, record.event_id) for record in records], [("1", "newest-head")])

    def test_seed_includes_an_active_units_registered_phase_branch(self) -> None:
        checkout, main = self.checkout_with_origin()
        phase = self.root / "phase"
        self.git(checkout, "worktree", "add", "-b", "phase", str(phase))
        member = self.unit(checkout)
        repo = checkout / ".git"
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}):
            worktrees.write_record(worktree_records.WorktreeRecord(
                1, str(phase), "phase", str(checkout), main, "main", member.name, ""))
            self.git(phase, "switch", "-qc", "phase-r2")
            commit = commit_repository(phase, "Local phase checkpoint", allow_empty=True)
            _ = self.history("active", member.id, self.event("1", commit, 100, "phase", repo))
            state = self.root / "stall-watch"
            with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
                self.assertEqual(self.seed(state), (0, "Created 1 checkpoint files.\n", ""))
                self.assertEqual(checkpoint_store.read_all(state)[0],
                                 [checkpoint_store.Checkpoint(member.id, "1", commit, 100, repo, "phase")])
            moved = replace(member, worktree=staff.PresentWorktree("other-machine", phase))
            with staff.supplied_snapshot(staff.StaffSnapshot((moved,))):
                self.assertEqual(self.seed(self.root / "moved-state"), (0, "Created 0 checkpoint files.\n", ""))

    def test_seed_refuses_a_worktree_path_reused_by_another_repository(self) -> None:
        checkout, _ = self.checkout_with_origin()
        phase = self.root / "reused"
        self.git(checkout, "worktree", "add", "-b", "old", str(phase))
        commit = commit_repository(phase, "Old checkpoint", allow_empty=True)
        shutil.rmtree(phase)
        self.git(self.root, "init", "-qb", "new", str(phase))
        _ = commit_repository(phase, "Unrelated repository", allow_empty=True)
        member = self.unit(phase)
        _ = self.history("active", member.id, self.event("1", commit, 100, "old", checkout / ".git"))
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            self.assertEqual(self.seed(self.root / "stall-watch"), (0, "Created 0 checkpoint files.\n", ""))

    def test_seed_skips_a_repository_without_origin_main(self) -> None:
        checkout = self.root / "checkout"
        self.git(self.root, "init", "-qb", "work", str(checkout))
        self.git(checkout, "remote", "add", "origin", ".")
        first = commit_repository(checkout, "First", allow_empty=True)
        second = commit_repository(checkout, "Second", allow_empty=True)
        repo = checkout / ".git"
        _ = self.history("active", "unit", self.event("1", first, 100, "first", repo),
                         self.event("2", second, 110, "second", repo))
        with staff.supplied_snapshot(staff.StaffSnapshot(())):
            self.assertEqual(self.seed(self.root / "stall-watch"),
                             (1, "Created 0 checkpoint files.\n", f"checkpoint seed: {repo}: origin/main is unavailable\n"))

    def test_seed_leaves_all_git_refs_unchanged(self) -> None:
        checkout = self.root / "checkout"
        repository = self.root / "metadata"
        origin = self.root / "origin"
        self.git(self.root, "init", "--bare", "-qb", "main", str(origin))
        self.git(self.root, "init", "-qb", "main", "--separate-git-dir", str(repository), str(checkout))
        main = commit_repository(checkout, "Main", allow_empty=True)
        self.git(checkout, "remote", "add", "origin", "../origin")
        self.git(checkout, "push", "origin", "main")
        self.git(checkout, "update-ref", "refs/remotes/origin/pr/17", main)
        self.git(checkout, "switch", "-qc", "work")
        commit = commit_repository(checkout, "Checkpoint", allow_empty=True)
        self.git(checkout, "switch", "--detach", main)
        other = commit_repository(checkout, "New origin main", allow_empty=True)
        self.git(checkout, "push", str(origin), f"{other}:refs/heads/main")
        self.git(checkout, "switch", "work")
        refs = ["git", "-C", str(checkout), "for-each-ref", "--format=%(refname) %(objectname) %(symref)"]
        before = subprocess.check_output(refs, timeout=TEST_HANG_GUARD_SECS)
        member = self.unit(checkout)
        event = {**self.event("1", commit, 100, "first", repository), "working_dir": str(checkout)}
        _ = self.history("active", member.id, event)
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            self.assertEqual(self.seed(self.root / "stall-watch"), (0, "Created 1 checkpoint files.\n", ""))
        self.assertEqual(subprocess.check_output(refs, timeout=TEST_HANG_GUARD_SECS), before)

    def test_seed_dry_run_lists_only_missing_files_without_writing(self) -> None:
        checkout, _ = self.checkout_with_origin()
        self.git(checkout, "switch", "-qc", "work")
        commit = commit_repository(checkout, "Checkpoint", allow_empty=True)
        member = self.unit(checkout)
        repository = checkout / ".git"
        state = self.root / "stall-watch"
        first = self.event("1", commit, 100, "first", repository)
        second = self.event("2", commit, 110, "second", repository)
        _ = self.history("active", member.id, first, second)
        first_line = f"{member.id}\t1\t{commit}\twork\n"
        second_line = f"{member.id}\t2\t{commit}\twork\n"
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            self.assertEqual(self.seed(state, "--dry-run"),
                             (0, "Would create 2 checkpoint files.\n" + first_line + second_line, ""))
            self.assertFalse(state.exists())
            self.assertTrue(checkpoint_store.save(state, checkpoint_store.from_event(member.id, first, repository)))
            path = checkpoint_store.checkpoint_path(state, member.id, "1", commit)
            before = path.read_bytes(), path.stat().st_mtime_ns
            self.assertEqual(self.seed(state, "--dry-run"), (0, "Would create 1 checkpoint files.\n" + second_line, ""))
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.seed(state, "--invalid"), (2, "", "Usage: stranded_checkpoints.py seed [--dry-run]\n"))

    def test_seed_reconciles_history_changes_after_branch_selection(self) -> None:
        checkout, _ = self.checkout_with_origin()
        self.git(checkout, "switch", "-qc", "work")
        commit = commit_repository(checkout, "Checkpoint", allow_empty=True)
        self.git(checkout, "push", "origin", "work")
        repo = checkout / ".git"
        first = self.event("1", commit, 100, "first", repo)
        second = self.event("2", commit, 100, "second", repo)
        third = self.event("3", commit, 100, "third", repo)
        newer = self.event("3", commit, 120, "newer", repo)
        void = {"event_type": "checkpoint_voided", "voided_event_id": "first"}
        drop = {"event_type": "phase_dropped", "phase_id": "2", "timestamp_epoch": 120}
        member = self.unit(checkout)
        save = checkpoint_store.save_seed

        def change_before_save(state: Path, records: list[checkpoint_store.Checkpoint]) -> tuple[int, list[str]]:
            self.assertCountEqual([record.event_id for record in records], ["first", "second", "third"])
            _ = self.history("active", member.id, first, second, third, void, drop, newer)
            return save(state, records)

        _ = self.history("active", member.id, first, second, third)
        state = self.root / "stall-watch"
        with (staff.supplied_snapshot(staff.StaffSnapshot((member,))),
              patch.object(checkpoint_store, "save_seed", side_effect=change_before_save)):
            self.assertEqual(self.seed(state), (0, "Created 0 checkpoint files.\n", ""))
        self.assertEqual(checkpoint_store.read_all(state), ([], []))

    def test_seed_replays_history_without_the_checkpoint_lock(self) -> None:
        state = self.root / "stall-watch"
        repository = self.root / "repo"
        commit = "1" * 40
        voided = checkpoint_store.Checkpoint("unit", "1", commit, 100, repository, "voided")
        dropped = voided._replace(phase="2", event_id="dropped")
        existing = voided._replace(phase="3", event_id="existing", reported=150)
        replacement = voided._replace(time=120, event_id="replacement")
        self.assertTrue(checkpoint_store.save(state, existing))
        replay = checkpoint_store.history_checkpoints

        def invalidate(*, verified: dict[tuple[str, str], checkpoint_store.Checkpoint]
                       ) -> checkpoint_store.HistoryCheckpoints:
            self.assertEqual(set(verified.values()), {voided, dropped})
            folder = os.open(state / "checkpoints", os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(folder)
            self.assertCountEqual(checkpoint_store.read_all(state)[0], [voided, dropped, existing])
            _ = self.history("active", "unit", self.event("1", commit, 100, "voided", repository),
                             self.event("2", commit, 100, "dropped", repository),
                             {"event_type": "checkpoint_voided", "voided_event_id": "voided"},
                             {"event_type": "phase_dropped", "phase_id": "2", "timestamp_epoch": 120},
                             self.event("1", commit, 120, "replacement", repository))
            self.assertTrue(checkpoint_store.save(state, replacement))
            return replay(verified=verified)

        with (patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "history")}),
              patch.object(checkpoint_store, "history_checkpoints", side_effect=invalidate)):
            self.assertEqual(checkpoint_store.save_seed(state, [voided, dropped, existing]), (0, []))
        records, problems = checkpoint_store.read_all(state)
        self.assertCountEqual(records, [existing, replacement])
        self.assertEqual(problems, [])

    def test_seed_reports_a_git_timeout_for_the_repository(self) -> None:
        checkout, main = self.checkout_with_origin()
        repo = checkout / ".git"
        _ = self.history("active", "unit", self.event("1", main, 100, "first", repo))
        with (staff.supplied_snapshot(staff.StaffSnapshot(())),
              patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)) as run):
            status, output, errors = self.seed(self.root / "stall-watch")
        self.assertEqual((status, output), (1, "Created 0 checkpoint files.\n"))
        self.assertIn(f"{repo}: {repo}: Git rev-parse exceeded its deadline", errors)
        self.assertGreater(cast(float, run.call_args.kwargs["timeout"]), 0)

    def test_seed_counts_missing_worktrees_and_reports_unreadable_history(self) -> None:
        missing = self.root / "removed-worktree"
        commit = "1" * 40
        _ = self.history("old", "old-unit", self.event("1", commit, 100, "no-path"),
                         {**self.event("2", commit, 110, "removed"), "working_dir": str(missing)},
                         self.event("3", commit, 120, "removed-repository", missing / ".git"))
        state = self.root / "stall-watch"
        summary = "Skipped 3 checkpoints of finished runs.\nCreated 0 checkpoint files.\n"
        with patch.object(staff, "snapshot", side_effect=AssertionError("read staff for no candidates")):
            self.assertEqual(self.seed(state), (0, summary, ""))
            broken = self.history("broken", "old-unit")
            _ = broken.write_bytes(b"\xff\n")
            self.assertEqual(self.seed(state), (1, summary, f"checkpoint seed: {broken}: incomplete history\n"))

    def test_seed_reports_git_read_errors(self) -> None:
        repository = self.root / "broken-repository"
        repository.mkdir()
        _ = self.history("run", "unit", self.event("1", "1" * 40, 100, "checkpoint", repository))
        state = self.root / "stall-watch"
        with staff.supplied_snapshot(staff.StaffSnapshot(())):
            status, output, errors = self.seed(state)
        self.assertEqual((status, output), (1, "Created 0 checkpoint files.\n"))
        self.assertIn(f"checkpoint seed: {repository}:", errors)
        self.assertIn("not a git repository", errors)
        self.assertEqual(checkpoint_store.read_all(state), ([], []))
