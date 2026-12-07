"""Move requests, outcomes and waits remain distinct in an append-only journal."""
from __future__ import annotations

import base64
import fcntl
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, TextIO, cast, override
from unittest.mock import Mock, patch

from scripts.accounts.home_test_support import scratch_account_home
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.accounts import accounts, moves, pane_moves, role_map, worker_names
from scripts.herdr import herdr, pane_launch, worker_panes
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import file_lock, machines, operation_deadline, process_start as process_probe, unit_runs
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import process_identity, session_records
from scripts.message.relay_identity import relay_senders_directory
from scripts.production import staff, session_staff
from scripts.production.staff_test_support import (
    StaffTestCase, fixture_member, fixture_worker, fixture_runtime_id,
)
from scripts.agents import inventory, pane_record, stop_results, stop_resume, worker_lifecycle
from scripts.whoami import account, agent_accounts, note_file
from scripts.whoami.account_test_support import create_claude_account, write_codex_auth


class SingleSessionMoveNoticeTests(unittest.TestCase):
    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(scratch_account_home(self.home, {"XDG_STATE_HOME": str(self.home / "state")}, clear=True))

    def move_lines(self, kind: Literal["unit", "showrunner", "top-level"], target: str, *, dry_run: bool) -> list[str]:
        owner = inventory.ListedSession("session-alpha", 123, "fixture-start", "alpha", kind,
                                        self.home / ".claude1", "fixture-login", "fixture", "")
        checked = accounts.MoveTargetReady(accounts.NamedAccount(target, self.home / ("." + target)))
        with (patch.object(accounts, "import_module", return_value=inventory),
              patch.object(inventory, "listing", return_value=[owner]),
              patch.object(accounts, "check_move_target", return_value=checked),
              patch.object(accounts, "session_account_label", return_value="claude1"),
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts(
                  units="claude4", showrunners="claude4")),
              patch.object(accounts, "move_sessions", return_value=(stop_results.ClaudeUp(
                  owner.session_id, "w1:p1", target),)) as move):
            result = accounts.move(owner.name, target, dry_run=dry_run)
        if dry_run:
            self.assertIsInstance(result, accounts.MoveDryRun)
            assert isinstance(result, accounts.MoveDryRun)
            move.assert_not_called()
            return list(result.lines)
        self.assertIsInstance(result, accounts.MoveStarted)
        assert isinstance(result, accounts.MoveStarted)
        move.assert_called_once()
        return result.stdout.splitlines()

    def test_move_outside_the_group_account_keeps_the_target_until_the_next_group_move(self) -> None:
        for kind in ("unit", "showrunner"):
            group = "units" if kind == "unit" else "showrunners"
            for dry_run in (False, True):
                with self.subTest(kind=kind, dry_run=dry_run):
                    lines = self.move_lines(kind, "claude3", dry_run=dry_run)
                    if dry_run:
                        notice = f"alpha would keep claude3 until the next move of {group}"
                        self.assertEqual(lines[-1], notice)
                        self.assertEqual(lines.count(notice), 1)
                    else:
                        self.assertEqual(lines[-1], "session-alpha: Claude is up on claude3 in w1:p1 (0.0 s)")
                        self.assertFalse(any("returns to" in line for line in lines))

    def test_move_to_the_group_account_has_no_return_notice(self) -> None:
        for kind in ("unit", "showrunner"):
            for dry_run in (False, True):
                with self.subTest(kind=kind, dry_run=dry_run):
                    lines = self.move_lines(kind, "claude4", dry_run=dry_run)
                    self.assertFalse(any("returns to" in line for line in lines))

    def test_ad_hoc_move_has_no_return_notice(self) -> None:
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                lines = self.move_lines("top-level", "claude3", dry_run=dry_run)
                self.assertFalse(any("returns to" in line for line in lines))

    def test_preview_reads_detached_context_only_for_listed_workers(self) -> None:
        kinds: tuple[Literal["unit", "showrunner", "top-level", "worker"], ...] = (
            "unit", "showrunner", "top-level", "worker")
        for kind in kinds:
            owner = inventory.ListedSession("session-alpha", 123, "fixture-start", "alpha", kind,
                                           self.home / ".claude1", "", "fixture", "")
            with (self.subTest(kind=kind),
                  patch.object(accounts, "detached_move_context", return_value="fixture run context") as context):
                line = accounts.move_preview_line(owner, "claude3")
                self.assertEqual(line, "alpha: session-alpha · stop, then resume on claude3 (from claude1)"
                                 + ("; fixture run context" if kind == "worker" else ""))
                if kind == "worker":
                    context.assert_called_once_with(owner.session_id)
                else:
                    context.assert_not_called()

    def test_stopped_personal_session_preview_needs_no_staff_record(self) -> None:
        checked = accounts.MoveTargetReady(accounts.NamedAccount("claude3", self.home / ".claude3"))
        with (patch.object(inventory, "listing", return_value=[]),
              patch.object(accounts, "check_move_target", return_value=checked)):
            result = accounts.move("personal-session", "claude3", dry_run=True)
        self.assertEqual(result, accounts.MoveDryRun("personal-session", (
            "personal-session: would resume on claude3 if its saved tab is local",)))


class GroupMoveLockTests(unittest.TestCase):
    """A move by hand waits for the quota check and refuses only when a move runs."""

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(scratch_account_home(home, {"XDG_STATE_HOME": str(home / "state")}, clear=True)))
        _ = self.enterContext(redirect_stderr(io.StringIO()))

    def hand_wait(self) -> moves.HandMoveWait:
        return moves.HandMoveWait("units", "claude3", moves.MoveInitiator.CONSOLE)

    def wait_for_record(self) -> moves.MoveProgress:
        for _ in range(500):
            if records := moves.read_move_progress():
                return records[0]
            _ = threading.Event().wait(0.01)
        self.fail("The move by hand wrote no waiting record.")

    def test_a_move_by_hand_waits_for_the_quota_check_and_then_starts(self) -> None:
        def hand() -> tuple[file_lock.LockResult, str]:
            with moves.group_move_lock("units", wait=self.hand_wait()) as claim:
                return claim, moves.group_lock_holder("units")

        with ThreadPoolExecutor(1) as pool:
            with moves.group_move_lock("units", moves.GroupLockHolder.QUOTA_CHECK) as quota:
                self.assertIs(quota, file_lock.LockResult.ACQUIRED)
                self.assertEqual(moves.group_lock_holder("units"), "the quota check")
                started = pool.submit(hand)
                record = self.wait_for_record()
                self.assertFalse(started.done())
            claim, holder = started.result(timeout=10)
        self.assertEqual((record.group, record.target, record.initiator), ("units", "claude3", moves.MoveInitiator.CONSOLE))
        self.assertTrue(record.active)
        row, = record.members
        self.assertIs(row.kind, moves.MoveMemberKind.REQUEST)
        assert isinstance(row.state, moves.MemberWaiting)
        self.assertEqual(row.state.holder, "the quota check")
        self.assertIs(claim, file_lock.LockResult.ACQUIRED)
        self.assertEqual(holder, "a move")
        self.assertEqual(moves.read_move_progress(), ())
        self.assertEqual(moves.group_lock_holder("units"), moves.UNKNOWN_LOCK_HOLDER)

    def test_a_move_by_hand_refuses_at_once_when_a_move_holds_the_lock(self) -> None:
        with moves.group_move_lock("units") as first:
            self.assertIs(first, file_lock.LockResult.ACQUIRED)
            with moves.group_move_lock("units", wait=self.hand_wait()) as second:
                self.assertIs(second, file_lock.LockResult.BUSY)
        self.assertEqual(moves.read_move_progress(), ())

    def test_a_move_by_hand_refuses_when_a_console_move_runs_during_the_quota_check(self) -> None:
        now = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember("unit", "unit"), moves.MoveQueued())
        running = moves.MoveProgress("b" * 32, "units", "claude2", "", moves.MoveInitiator.CONSOLE, now, (member,))
        moves.write_move_progress(moves.TrackedMove(running, moves.own_claim_owner(), now))
        with moves.group_move_lock("units", moves.GroupLockHolder.QUOTA_CHECK):
            with moves.group_move_lock("units", wait=self.hand_wait()) as claim:
                self.assertIs(claim, file_lock.LockResult.BUSY)
        self.assertEqual([record.batch_id for record in moves.read_move_progress()], ["b" * 32])

    def test_a_waiting_record_of_an_ended_process_reads_as_failed(self) -> None:
        now = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember("units", "units"),
                                          moves.MemberWaiting(now, "the quota check", "claude3"), moves.MoveMemberKind.REQUEST)
        progress = moves.MoveProgress("c" * 32, "units", "claude3", "", moves.MoveInitiator.CONSOLE, now, (member,))
        moves.write_move_progress(moves.TrackedMove(progress, moves.ClaimOwner(2 ** 22 + 1, "1"), now))
        record, = moves.read_move_progress()
        self.assertFalse(record.active)
        self.assertIsInstance(record.members[0].state, moves.MemberMoveFailed)

    def test_stopped_move_keeps_its_saved_end_and_member_counts(self) -> None:
        now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        end = now + timedelta(minutes=1)
        rows = (
            moves.MoveMemberProgress(moves.MoveMember("moved", "moved"),
                                      moves.MemberMoved(end, end - now, "start", "claude5")),
            moves.MoveMemberProgress(moves.MoveMember("skipped", "skipped"),
                                      moves.MemberMoveFailed(end, timedelta(), "Stopped by nate", "claude5",
                                                             failure_kind=moves.MoveFailureKind.USER_STOP),
                                      source_account="claude4"),
        )
        progress = moves.MoveProgress("d" * 32, "units", "claude5", "", moves.MoveInitiator.CONSOLE, now, rows,
                                      selection_id="e" * 32, stopped=moves.StoppedGroupMove("claude6", end, restored=True))
        moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), end, ended=end))

        finished = moves.read_tracked_move(progress.batch_id)
        self.assertEqual(finished.ended, end)
        self.assertEqual(finished.progress.selection_id, "e" * 32)
        self.assertEqual(finished.progress.stopped, moves.StoppedGroupMove("claude6", end, restored=True))
        self.assertEqual((finished.progress.moved_count, finished.progress.not_moved_count), (1, 1))
        self.assertFalse(finished.progress.active)
        self.assertEqual(finished.progress.members[1].source_account, "claude4")
        skipped = finished.progress.members[1].state
        assert isinstance(skipped, moves.MemberMoveFailed)
        self.assertEqual((skipped.failure_kind, skipped.reason), (moves.MoveFailureKind.USER_STOP, "Stopped by nate"))

    def test_stopping_a_batch_clears_only_its_unchanged_latest_requests(self) -> None:
        obsolete = moves.LatestMoveRequest("a" * 32, "group:units")
        newer = moves.LatestMoveRequest("b" * 32, "group:units")
        cleared, replaced, unrelated = (fixture_runtime_id(name) for name in ("cleared", "replaced", "unrelated"))
        moves.write_latest_request(cleared, obsolete)
        moves.write_latest_request(replaced, obsolete)
        moves.write_latest_request(unrelated, newer)
        before = moves.pending_move_requests()
        moves.write_latest_request(replaced, newer)
        with patch.object(moves, "pending_move_requests", return_value=before):
            moves.remove_group_batch_requests(obsolete.request_id)
        self.assertIsInstance(moves.read_latest_request(cleared), moves.NoLatestMoveRequest)
        self.assertEqual(moves.read_latest_request(replaced), newer)
        self.assertEqual(moves.read_latest_request(unrelated), newer)

    def test_stopping_a_batch_keeps_recovery_on_its_original_destination(self) -> None:
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        identity = fixture_runtime_id("stop-move-needs-recovery")
        failure = moves.MemberMoveFailed(at, timedelta(), "The start failed.", "claude5", stopped=True)
        interrupted = moves.MemberMoveFailed(at, timedelta(), "Stopped by nate", "claude5", stopped=True,
                                             failure_kind=moves.MoveFailureKind.USER_STOP)
        unconfirmed = moves.MemberMoveFailed(at, timedelta(), "The stop result was lost.", "claude5")
        retained = moves.MemberRetainedOnAccount(at, timedelta(), "The replacement runs on claude3.", "claude5",
                                                 account="claude3")
        cases = (("resume failed", failure, False, failure),
                 ("admission before the signal", moves.MemberMoving(at, "claude5"), True, interrupted),
                 ("unconfirmed stop", unconfirmed, True, replace(unconfirmed, stopped=True)),
                 ("replacement stays on its account", retained, True, retained))
        stop_lines = cast(Callable[[moves.MoveProgress, str], str], vars(accounts)["_stop_move_lines"])
        for index, (case, state, receipt, expected) in enumerate(cases, start=1):
            with self.subTest(case=case):
                batch = f"{index:032x}"
                member = moves.MoveMemberProgress(moves.MoveMember(identity, "director"), state, source_account="claude4")
                progress = moves.MoveProgress(batch, "units", "claude5", "", moves.MoveInitiator.CONSOLE, at, (member,))
                moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"))
                if receipt:
                    self.assertTrue(moves.record_group_admission(batch, identity, identity, "claude5"))
                    self.assertFalse(moves.record_group_admission(batch, identity, identity, "claude6"))
                    self.assertEqual(moves.group_admission_target(batch, identity), "claude5")
                moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
                moves.finish_stopped_group_batch(moves.read_tracked_move(batch),
                                                moves.GroupStopRequest("claude6", "prior selection", at))

                recovery = moves.read_latest_request(identity)
                finished = moves.read_tracked_move(batch)
                if isinstance(expected, moves.MemberRetainedOnAccount):
                    self.assertIsInstance(recovery, moves.NoLatestMoveRequest)
                    self.assertIn("director: not moved, stays on claude3.", stop_lines(finished.progress, "claude6"))
                else:
                    assert isinstance(recovery, moves.LatestMoveRequest)
                    self.assertNotEqual(recovery.request_id, batch)
                    self.assertEqual(recovery.target, "claude5")
                self.assertEqual(finished.progress.members[0].state, expected)
                self.assertEqual((finished.progress.moved_count, finished.progress.not_moved_count), (0, 1))


class MoveRegistryTests(unittest.TestCase):
    home: Path = Path()
    directory: Path = Path()
    identity: str = fixture_runtime_id("registry move")

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(scratch_account_home(self.home, {"XDG_STATE_HOME": str(self.home / "state")}, clear=True))
        self.directory = session_records.sessions_dir()
        self.directory.mkdir(parents=True)
        _ = self.enterContext(patch.object(session_records, "process_start", return_value="generation"))
        _ = self.enterContext(patch.object(os, "kill"))

    def register(self, pid: int, identity: str, *, started: str = "generation") -> Path:
        path = self.directory / f"{pid}.json"
        _ = path.write_text(json.dumps({"pid": pid, "sessionId": identity, "procStart": started,
                                        "name": "fixture", "messagingSocketPath": "", "updatedAt": 1}))
        return path

    def test_hand_move_retry_keeps_the_queue_format_when_it_transfers(self) -> None:
        request_id = "a" * 32
        retry = moves.SavedMoveRequestKey("b" * 32, "group:showrunners", False)
        owner = moves.ClaimOwner(123, "parent")
        child = moves.ClaimOwner(456, "child")
        saved = moves.latest_request_path(self.identity)
        queue = saved.parent.with_name("hand-move-queues") / saved.name

        self.assertEqual(moves.queue_hand_move(self.identity, request_id, owner, retry=retry), retry)
        self.assertEqual(cast(object, json.loads(queue.read_text())), {request_id: [owner.pid, owner.start]})
        self.assertTrue(moves.set_claim_owner(self.identity, request_id, child))
        self.assertEqual(cast(object, json.loads(queue.read_text())), {request_id: [child.pid, child.start]})
        self.assertEqual(moves.queue_hand_move(self.identity, request_id, child), retry)

        moves.end_hand_move(self.identity, request_id)
        self.assertIsInstance(moves.queue_hand_move(self.identity, request_id, owner), moves.NoSavedMoveRetry)

    def test_invalid_retry_metadata_does_not_block_a_new_hand_move(self) -> None:
        request_id = "a" * 32
        saved = moves.latest_request_path(self.identity)
        retries = saved.parent.with_name("hand-move-retries") / saved.name
        retries.parent.mkdir(parents=True)
        _ = retries.write_text("null")

        _ = moves.queue_hand_move(self.identity, request_id, moves.ClaimOwner(123, "parent"))

        self.assertTrue(moves.hand_move_is_queued(self.identity, request_id))
        self.assertFalse(retries.exists())

    def test_an_unreadable_other_record_cannot_hide_a_live_session(self) -> None:
        other = self.directory / "123.json"
        target = self.register(456, self.identity)
        for contents in ("{", json.dumps({
                "pid": 123, "sessionId": fixture_runtime_id("another move"), "procStart": "generation",
        })):
            _ = other.write_text(contents)
            with (self.subTest(contents=contents),
                  patch.object(Path, "iterdir", return_value=iter((other, target))),
                  patch.object(time, "monotonic", return_value=0.25),
                  patch.object(time, "sleep") as sleep):
                self.assertEqual(session_records.session_liveness(self.identity, deadline=0.3),
                                 session_records.LiveSessionProcess(456))
            sleep.assert_not_called()
        target.unlink()

        def check_pid(pid: int, signal: int) -> None:
            self.assertEqual(signal, 0)
            if pid == 456:
                raise ProcessLookupError()
            self.fail(f"checked unrelated process {pid}")

        with patch.object(os, "kill", side_effect=check_pid):
            observed = session_records.session_liveness_at_process(
                self.identity, session_records.LiveSessionProcess(456, "generation"), deadline=float("inf"))
        self.assertEqual(observed, session_records.SessionNotLive())

        policy = session_records.retry_policy()
        after_two_scans = (2 * policy.registry_reads + 1) * policy.registry_delay_seconds
        normal_deadline = after_two_scans + 1
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "shutdown.conf")
        stop_move = cast(Callable[[stop_resume.MoveStopAttempt, float], stop_results.StopResult],
                         vars(stop_resume)["_stop_move"])
        member = stop_resume.ResolvedMoveMember(pane_launch.NativeLaunchReference(self.identity), "fixture")
        attempt = stop_resume.MoveStopAttempt(
            stop_resume.MoveStopTarget(member, self.identity, stop_resume.StoppedMoveSource()),
            lambda: self.fail("a missing session must not record a stop"))
        for written_at, deadline, via_worker, zero_delay, resume_at in (
                (after_two_scans, normal_deadline, False, False, 0.0),
                (None, normal_deadline, False, False, 0.0),
                (after_two_scans, normal_deadline, True, False, 0.0),
                (0.32, 0.35, False, False, 0.0),
                (0.34, 0.35, False, False, 0.0),
                (0.349, 0.35, False, False, 0.0),
                (0.349, 0.35, False, False, 0.47),
                (None, normal_deadline, False, True, 0.0)):
            now = 0.0
            _ = other.write_text("{")
            if zero_delay:
                _ = write_config_fixture(config / "session_retries.conf", "registry_reads=1\nregistry_delay_seconds=0\n")

            def advance(delay: float) -> None:
                nonlocal now
                if zero_delay:
                    self.fail("invalid retry settings must stop the lookup before a pause")
                wake_at = now + delay
                if wake_at >= deadline:
                    wake_at = max(wake_at, resume_at)
                if written_at is not None and now < written_at <= wake_at:
                    now = written_at
                    _ = self.register(123, fixture_runtime_id("another move"))
                now = wake_at

            with (self.subTest(written_at=written_at, deadline=deadline, via_worker=via_worker, zero_delay=zero_delay,
                               resume_at=resume_at),
                  patch.object(time, "monotonic", lambda: now),
                  patch.object(stop_resume, "monotonic", lambda: now),
                  patch.object(time, "sleep", advance),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(herdr, "shared_session", return_value="fixture"),
                  patch.object(pane_record, "read_strict", return_value={})):
                if via_worker:
                    stopped = stop_move(attempt, float("inf"))
                else:
                    with operation_deadline.within(deadline):
                        stopped = stop_resume.stop_target(self.identity, strict=True)
                if zero_delay:
                    assert isinstance(stopped, stop_results.StopFailed)
                    self.assertIn("registry_delay_seconds='0': expected a finite delay greater than zero", stopped.reason)
                elif written_at is not None:
                    self.assertEqual(stopped, stop_results.SessionNotFound(self.identity))
                    self.assertGreaterEqual(now, written_at)
                else:
                    self.assertIsInstance(stopped, stop_results.StopUnproved)
                    self.assertGreaterEqual(now, deadline)

    def test_a_move_waits_for_its_own_registry_write_past_the_short_retry_limit(self) -> None:
        path = self.directory / "456.json"
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf")
        policy = session_records.retry_policy()
        move = cast(Callable[[str, str, str, str, float, herdr.Herdr, float], stop_resume.ResumeResult],
                    vars(stop_resume)["_resume_move"])
        after_short_retries = (2 * policy.registry_reads + 1) * policy.registry_delay_seconds
        iterdir = Path.iterdir
        for written_at, confirming, deadline, scan_crosses_deadline in (
                (after_short_retries, False, after_short_retries + 1, False),
                (3.6, True, 4.6, False), (3.61, True, 3.625, False),
                (3.61, False, 3.625, False), (3.61, False, 3.625, True)):
            now = 0.0
            _ = path.write_text("{")

            def advance(delay: float) -> None:
                nonlocal now
                now += delay
                if now >= written_at:
                    _ = self.register(456, self.identity)

            def scan(directory: Path) -> Iterator[Path]:
                if scan_crosses_deadline and directory == self.directory and now == 0.0:
                    advance(deadline)
                return iterdir(directory)

            with (self.subTest(written_at=written_at, confirming=confirming, deadline=deadline,
                               scan_crosses_deadline=scan_crosses_deadline),
                  patch.object(time, "monotonic", lambda: now),
                  patch.object(stop_resume, "monotonic", lambda: now),
                  patch.object(time, "sleep", advance),
                  patch.object(Path, "iterdir", scan),
                  patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(
                      self.home / ".claude6"))):
                if confirming:
                    resumed = stop_results.ClaudeUp(self.identity, "w1:p1", "claude6", pid=456)

                    def check_stay(*_arguments: object) -> str:
                        self.assertEqual(worker_lifecycle.effective_deadline(), deadline)
                        return ""

                    with (patch.object(stop_resume, "resume", return_value=resumed),
                          patch.object(stop_resume, "_check_stay", side_effect=check_stay) as stay,
                          patch.object(stop_resume, "_early_exit") as early_exit,
                          patch.object(Path, "iterdir", side_effect=AssertionError("scanned unrelated records"))):
                        observed = move(self.identity, "claude6", "", "move", now, herdr.Herdr("fixture"), deadline)
                    stay.assert_called_once_with(self.identity, "w1:p1", "claude6", 456, "generation", "", "move")
                    early_exit.assert_not_called()
                else:
                    with operation_deadline.within(deadline):
                        observed = stop_resume.running_on_account(self.identity, "w1:p1")
                assert isinstance(observed, stop_results.ClaudeUp)
                self.assertEqual((observed.session_id, observed.account, observed.pid), (self.identity, "claude6", 456))
                self.assertGreaterEqual(now, written_at)
                self.assertLessEqual(now, deadline)

    def test_the_registry_limits_mac_process_reads_to_the_remaining_deadline(self) -> None:
        other = self.directory / "123.json"
        target = self.register(456, self.identity)
        started = "Wed Dec  2 12:25:21 2026"
        _ = target.write_text(target.read_text().replace("generation", started))
        read_text = Path.read_text

        def read_ps(arguments: list[str], *, timeout: float, **options: object) -> subprocess.CompletedProcess[str]:
            self.assertTrue(options["capture_output"])
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 0.05)
            return subprocess.CompletedProcess(arguments, 0, f"{started} S", "")

        for expired in (False, True):
            _ = other.write_text("{" if expired else json.dumps({
                "pid": 123, "sessionId": fixture_runtime_id("other mac session"), "procStart": started,
            }))
            now = 0.25

            def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                nonlocal now
                if path == other and expired:
                    now = 0.3
                return read_text(path, encoding=encoding, errors=errors)

            with (self.subTest(expired=expired),
                  patch.object(Path, "iterdir", return_value=iter((target, other))),
                  patch.object(Path, "read_text", read),
                  patch.object(time, "monotonic", lambda: now),
                  patch.object(session_records, "sys", SimpleNamespace(platform="darwin")),
                  patch.object(process_probe, "sys", SimpleNamespace(platform="darwin")),
                  patch.object(subprocess, "run", side_effect=read_ps) as ps):
                observed = session_records.session_liveness(self.identity, deadline=0.3)
            if expired:
                self.assertIsInstance(observed, session_records.SessionLivenessUnknown)
                ps.assert_not_called()
            else:
                self.assertEqual(observed, session_records.LiveSessionProcess(456))
                self.assertEqual(ps.call_count, 2)

        same_process = cast(Callable[[int, str], bool], vars(stop_resume)["_same_process"])
        with (self.subTest(inherited_stop_deadline=True),
              patch.object(time, "monotonic", return_value=0.25),
              patch.object(session_records, "sys", SimpleNamespace(platform="darwin")),
              patch.object(session_records, "process_start", process_identity.process_start),
              patch.object(process_identity, "sys", SimpleNamespace(platform="darwin")),
              patch.object(process_probe, "sys", SimpleNamespace(platform="darwin")),
              patch.object(subprocess, "run", side_effect=read_ps),
              operation_deadline.within(0.3)):
            self.assertTrue(same_process(456, started))

        deadline = 0.35
        delay = session_records.retry_policy().registry_delay_seconds
        _ = other.write_text(json.dumps({"pid": 123, "sessionId": fixture_runtime_id("other mac session"),
                                        "procStart": started}))
        relay_directory = relay_senders_directory()
        relay_directory.mkdir(parents=True)
        for saved_relay in (False, True):
            now = deadline + delay / 4
            probed: list[int] = []
            if saved_relay:
                _ = (relay_directory / "456").write_text("fixture")
                _ = (relay_directory / "456.identity").write_text(json.dumps({"sender": "fixture", "started": "old"}))

            def slow_ps(arguments: Sequence[str], *, timeout: float, **options: object) -> subprocess.CompletedProcess[str]:
                nonlocal now
                self.assertTrue(options["capture_output"])
                pid = int(arguments[arguments.index("-p") + 1])
                probed.append(pid)
                if pid == 123:
                    now += delay / 4
                    return subprocess.CompletedProcess(arguments, 0, f"{started} S" if "stat=" in arguments else started)
                now += timeout
                raise subprocess.TimeoutExpired(arguments, timeout)

            with (self.subTest(final_scan=True, saved_relay=saved_relay),
                  patch.object(Path, "iterdir", return_value=iter((other, target))),
                  patch.object(time, "monotonic", lambda: now),
                  patch.object(stop_resume, "monotonic", lambda: now),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(session_records, "sys", SimpleNamespace(platform="darwin")),
                  patch.object(session_records, "process_start", process_identity.process_start),
                  patch.object(process_identity, "sys", SimpleNamespace(platform="darwin")),
                  patch.object(process_probe, "sys", SimpleNamespace(platform="darwin")),
                  patch.object(subprocess, "run", side_effect=slow_ps),
                  operation_deadline.within(deadline)):
                stopped = stop_resume.stop_target(self.identity, strict=True)
                self.assertIsInstance(stopped, stop_results.StopUnproved)
                self.assertEqual(probed, [123, 456])
                self.assertAlmostEqual(now, deadline + delay)

        with self.subTest(legacy=True), socket.socket(socket.AF_UNIX) as connection:
            socket_path = self.home / "socket"
            connection.bind(str(socket_path))
            other.unlink()
            _ = target.write_text(json.dumps({"pid": 456, "sessionId": self.identity, "name": "fixture",
                "messagingSocketPath": str(socket_path), "updatedAt": 1}))
            registry = session_records.read_registry()
            now = 0.25
            with patch.object(time, "monotonic", lambda: now), operation_deadline.within(0.3):
                self.assertEqual(session_records.session_liveness(self.identity, registry=registry),
                                 session_records.LiveSessionProcess(456))
                now = 0.3
                self.assertIsInstance(session_records.session_liveness(self.identity, registry=registry),
                                      session_records.SessionLivenessUnknown)
                self.assertIsInstance(session_records.session_liveness(self.identity),
                                      session_records.SessionLivenessUnknown)

    def test_a_proved_target_repairs_a_saved_failure(self) -> None:
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        failure = moves.MemberMoveFailed(now, timedelta(seconds=1), "session registry unreadable", "claude6")
        owner = staff.StaffRow(staff.StaffId(fixture_runtime_id("moved unit")), "unit", "fixture", staff.StaffRoot(),
                               current_session=staff.native_id(self.identity), unit_type=staff.UnitDetails("direct"))
        cases = (
            (456, self.identity, ".claude6", "generation", True),
            (457, fixture_runtime_id("on the source"), ".claude4", "generation", False),
            (458, fixture_runtime_id("reused pid"), ".claude6", "old generation", False),
            (459, fixture_runtime_id("moved native session"), ".claude6", "generation", True),
            (460, fixture_runtime_id("different folder"), "example/.claude6", "generation", False),
        )
        members: list[moves.MoveMemberProgress] = []
        expected: list[moves.MoveMemberState] = []
        homes: dict[int, Path] = {}
        for pid, identity, directory, started, recovered in cases:
            reference, kind = ((owner.id, moves.MoveMemberKind.STAFF) if identity == owner.current_session
                               else (identity, moves.MoveMemberKind.NATIVE))
            members.append(moves.MoveMemberProgress(moves.MoveMember(reference, Path(directory).name[1:]), failure, kind))
            expected.append(moves.MemberMoved(now, failure.elapsed, target="claude6") if recovered else failure)
            homes[pid] = self.home / directory
            _ = self.register(pid, identity, started=started)
        move = moves.MoveProgress("b" * 32, "units", "claude6", "", moves.MoveInitiator.HAND, now, tuple(members))
        tracked = moves.TrackedMove(move, moves.ClaimOwner(21, "move process"), now)

        def configured(pid: int) -> account.ConfiguredClaudeFolder:
            return account.ConfiguredClaudeFolder(homes[pid])

        machine_config = Path(os.environ["CONF_DIR"]) / "machines.conf"
        for machine, local_platform, hostname_fails, ended, writer, recovers in (
                ("", "linux", False, False, process_probe.Started("move process"), False),
                ("", "linux", False, False, process_probe.Unreadable("writer status unreadable"), False),
                ("", "linux", False, True, process_probe.Started("move process"), True),
                ("", "linux", False, False, process_probe.Gone(), True),
                ("Nates-MacBook-Pro-2023", "linux", False, True, process_probe.Gone(), False),
                ("Nates-MacBook-Pro-2023", "darwin", False, True, process_probe.Gone(), False),
                ("", "linux", True, True, process_probe.Gone(), True),
                (role_map.ROLE_MAP_HOST, "linux", True, True, process_probe.Gone(), False)):
            _ = write_config_fixture(machine_config, f"{role_map.ROLE_MAP_HOST}.platform={local_platform}\n")
            hostname = Mock(return_value=role_map.ROLE_MAP_HOST,
                            side_effect=OSError("hostname unavailable") if hostname_fails else None)
            with (self.subTest(machine=machine, local_platform=local_platform, hostname_fails=hostname_fails,
                               ended=ended, writer=writer),
                  patch.object(moves, "socket", SimpleNamespace(gethostname=hostname)),
                  patch.object(sys, "platform", "linux"),
                  patch.object(process_probe, "process_start", return_value=writer),
                  patch.object(account, "process_config_dir", side_effect=configured),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner,)))):
                tracked = replace(tracked, progress=replace(move, machine=machine))
                if ended:
                    moves.finish_move_progress(tracked)
                else:
                    moves.write_move_progress(tracked)
                visible, = moves.read_move_progress()
                if not machine:
                    hostname.assert_not_called()
                self.assertEqual(moves.read_tracked_move(move.batch_id).progress, visible)
                self.assertEqual([row.state for row in visible.members], expected if recovers else [failure] * len(members))
                if machine:
                    self.assertEqual(visible, tracked.progress)
                    self.assertEqual(moves.recorded_retryable_members((visible,)),
                                     {(move.batch_id, row.member.reference) for row in members})

    def test_move_progress_reads_machine_settings_once_only_when_a_row_can_recover(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "machines.conf")
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        member = moves.MoveMember(self.identity, "fixture")
        moved = moves.MoveMemberProgress(member, moves.MemberMoved(now, timedelta(), target="claude6"),
                                        moves.MoveMemberKind.NATIVE)
        finished = moves.MoveProgress("a" * 32, "sessions", "claude6", "", moves.MoveInitiator.HAND, now,
                                      (moved,), machine="Nates-MacBook-Pro-2023")
        owner = moves.ClaimOwner(21, "move process")
        moves.finish_move_progress(moves.TrackedMove(finished, owner, now))
        failure = moves.MemberMoveFailed(now, timedelta(), "session registry unreadable", "claude6")
        with (patch.object(sys, "platform", "linux"),
              patch.object(socket, "gethostname", return_value="fixture-host"),
              patch.object(machines, "workstations", wraps=machines.workstations) as workstations):
            self.assertEqual(moves.read_move_progress(), (finished,))
            workstations.assert_not_called()
            for batch, machine in (("b" * 32, role_map.ROLE_MAP_HOST), ("c" * 32, finished.machine)):
                progress = replace(finished, batch_id=batch, machine=machine, members=(replace(moved, state=failure),))
                moves.finish_move_progress(moves.TrackedMove(progress, owner, now))
            self.assertEqual(len(moves.read_move_progress()), 3)
            workstations.assert_called_once_with()


class MoveJournalTests(unittest.TestCase):
    home: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {"XDG_STATE_HOME": str(self.home / "state")}, clear=True)))

    def common(self, *, tool: str = "codex", subject: str = "workers") -> moves.MoveCommon:
        self.assertIn(tool, ("claude", "codex"))
        return moves.MoveCommon(at="2026-10-13T12:00:00+00:00",
            tool="claude" if tool == "claude" else "codex", subject=subject, move_id="transition-1")

    def requested(self) -> moves.RequestedMove:
        return {**self.common(), "kind": "requested", "scope": "group", "from": "codex1", "to": "codex2",
            "why": "quota refusal", "window": "unknown", "cause": "refusal"}

    def test_replay_evidence_excludes_failed_requests_and_includes_scheduled_claude_routes(self) -> None:
        first: moves.RequestedMove = {**self.requested(), "cause": "auto", "why": "auto: workers-first"}
        failed: moves.RequestedMove = {**first, "move_id": "failed", "why": "auto: workers-retry"}
        unrelated: moves.RequestedMove = {**first, "subject": "units", "move_id": "units", "why": "auto: units"}
        moves.append_move(first)
        moves.append_move(failed)
        failed_common: moves.MoveCommon = {**self.common(), "move_id": "failed"}
        moves.append_move(moves.FailedMove(**failed_common, kind="failed", reason="refused"))
        moves.append_move(unrelated)
        moves.append_routing(moves.RoutedToClaude(kind="routed to claude", at=self.common()["at"],
            tool="codex", fallback_at=self.common()["at"], owner="codex1", cause="auto",
            why="auto: workers-claude", moved=["direct"]))
        evidence = moves.recorded_auto_entries()
        self.assertIsInstance(evidence, moves.RecordedAutoEntries)
        assert isinstance(evidence, moves.RecordedAutoEntries)
        self.assertEqual(evidence.entry_ids, frozenset({"workers-first", "workers-claude"}))

    def test_replay_keeps_current_requests_with_a_route_without_why(self) -> None:
        first: moves.RequestedMove = {**self.requested(), "cause": "auto", "why": "auto: first"}
        second: moves.RequestedMove = {**first, "move_id": "second", "why": "auto: second"}
        legacy_route = {"kind": "routed to claude", "at": first["at"], "tool": "codex",
                        "fallback_at": first["at"], "owner": "codex1", "cause": "auto", "moved": ["direct"]}
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        saved = "".join(json.dumps(row) + "\n" for row in (first, legacy_route, second))
        _ = path.write_text(saved)

        evidence = moves.read_replay_evidence()

        self.assertEqual(evidence, moves.MoveReplayEvidence((first, second),
            moves.RecordedAutoEntries(frozenset({"first", "second"}))))
        self.assertEqual(moves.read_journal(), [first, {**legacy_route, "why": "auto"}, second])
        self.assertEqual(path.read_text(), saved)

        for bad_route in ({**legacy_route, "why": None}, {**legacy_route, "moved": "direct"}):
            with self.subTest(route=bad_route):
                _ = path.write_text("".join(json.dumps(row) + "\n" for row in (first, bad_route, second)))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(moves.read_replay_evidence(), moves.UnreadableMoveJournal())

    def test_replay_reader_skips_only_a_torn_final_line_and_holds_the_journal_lock(self) -> None:
        moves.append_move({**self.requested(), "cause": "auto", "why": "auto: first"})
        path = moves.store_file()
        valid = path.read_bytes()
        for suffix, torn in ((b'{"kind":', True), (b'\xff', True),
                             (b'{broken\n', False), (b'{broken\n' + valid, False)):
            with self.subTest(suffix=suffix):
                _ = path.write_bytes(valid + suffix)
                output = io.StringIO()
                with redirect_stdout(output), patch.object(fcntl, "flock", wraps=fcntl.flock) as flock:
                    evidence = moves.recorded_auto_entries()
                self.assertTrue(flock.called)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                if torn:
                    self.assertIsInstance(evidence, moves.RecordedAutoEntries)
                    assert isinstance(evidence, moves.RecordedAutoEntries)
                    self.assertEqual(evidence.entry_ids, frozenset({"first"}))
                    self.assertIn("moves.jsonl", output.getvalue())
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(len(moves.read_journal()), 1)
                else:
                    self.assertIsInstance(evidence, moves.UnreadableMoveJournal)
                self.assertEqual(path.read_bytes(), valid + suffix)

    def test_an_auto_entry_read_recovers_interrupted_worker_name_conversion(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        row = {**self.requested(), "cause": "auto", "why": "auto: recovered"}
        complete = json.dumps(row) + "\n"
        _ = path.write_text(complete[:70] + "damaged old bytes\n")
        recovery = path.with_name(f".{path.name}.workers")
        _ = recovery.write_text(complete)
        with patch.object(fcntl, "flock", wraps=fcntl.flock) as flock:
            evidence = moves.recorded_auto_entries()
        self.assertEqual(evidence, moves.RecordedAutoEntries(frozenset({"recovered"})))
        self.assertEqual(path.read_text(), complete)
        self.assertFalse(recovery.exists())
        self.assertTrue(any(call.args[1] == fcntl.LOCK_EX for call in flock.call_args_list))

    def test_move_and_routing_appends_write_one_complete_encoded_line(self) -> None:
        with patch.object(os, "write", wraps=os.write) as write:
            moves.append_move(self.requested())
        write.assert_called_once()
        line = cast(bytes, write.call_args.args[1])
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line)["move_id"], "transition-1")
        with patch.object(os, "write", wraps=os.write) as write:
            moves.append_routing(moves.RoutedToClaude(kind="routed to claude", at=self.common()["at"],
                tool="codex", fallback_at=self.common()["at"], owner="codex1", cause="auto",
                why="auto: route", moved=["direct"]))
        write.assert_called_once()
        self.assertTrue(cast(bytes, write.call_args.args[1]).endswith(b"\n"))

    def test_append_after_schema_invalid_torn_tail_preserves_readable_replay_history(self) -> None:
        """F003: syntactically valid JSON can still be an interrupted journal row."""
        first: moves.RequestedMove = {**self.requested(), "cause": "auto", "why": "auto: first"}
        second: moves.RequestedMove = {**first, "move_id": "second", "why": "auto: second"}
        moves.append_move(first)
        path = moves.store_file()
        valid = path.read_bytes()
        _ = path.write_bytes(valid + b"{}")
        with redirect_stdout(io.StringIO()):
            before = moves.recorded_auto_entries()
        self.assertEqual(before, moves.RecordedAutoEntries(frozenset({"first"})))
        moves.append_move(second)
        self.assertEqual(moves.recorded_auto_entries(), moves.RecordedAutoEntries(frozenset({"first", "second"})))
        self.assertEqual(moves.read_moves(), [first, second])
        self.assertTrue(path.read_bytes().startswith(valid))

    def test_move_append_finishes_a_short_write_without_repeating_the_prefix(self) -> None:
        write = os.write
        calls: list[bytes] = []

        def short_write(descriptor: int, data: bytes) -> int:
            calls.append(data)
            return write(descriptor, data[:7] if len(calls) == 1 else data)

        with patch.object(os, "write", short_write):
            moves.append_move(self.requested())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0][7:])
        self.assertEqual(moves.read_moves(), [self.requested()])

    def test_every_transition_kind_round_trips_without_losing_its_semantics(self) -> None:
        entries: list[moves.MoveWriteEntry] = [
            self.requested(),
            moves.ConfirmedMove(**self.common(), kind="confirmed", home="/temporary/codex2", worker="worker-a"),
            moves.ConfirmedMove(**self.common(tool="claude", subject="conversation: unit"),
                kind="confirmed", config_dir="/temporary/claude3"),
            moves.FailedMove(**self.common(), kind="failed", reason="old writer still live"),
            moves.WaitedMove(**self.common(), kind="waited", window="five_hour", reset="2026-10-13T12:19:00+00:00"),
            moves.WaitEndedMove(**self.common(), kind="wait ended"),
            moves.NoRoomMove(**self.common(), kind="no room", earliest_reset="2026-10-15T12:00:00+00:00"),
            moves.RoomAgainMove(**self.common(), kind="room again", label="codex2"),
        ]
        for entry in entries:
            moves.append_move(entry)
        self.assertEqual(moves.read_moves(), entries)
        path = self.home / ".local/state/accounts/moves.jsonl"
        self.assertEqual(len(path.read_text().splitlines()), len(entries))
        self.assertEqual({entry["move_id"] for entry in moves.read_moves()}, {"transition-1"})

    def test_legacy_labels_are_normalized_without_rewriting_the_journal(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            {**self.requested(), "from": "codex 1", "to": "claude 2"},
            {**self.common(), "kind": "room again", "label": "codex 1"},
        ]
        original = "".join(json.dumps(entry) + "\n" for entry in records).encode()
        _ = path.write_bytes(original)
        loaded = moves.read_moves()
        self.assertEqual(loaded[0].get("from"), "codex1")
        self.assertEqual(loaded[0].get("to"), "claude2")
        self.assertEqual(loaded[1].get("label"), "codex1")
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_home_labels_use_the_role_evidence_in_force_at_each_move(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        roles = path.with_name("roles.jsonl")
        evidence = [
            {"at": "2026-10-12T00:00:00Z", "role": "unit", "label": "default", "account_label": "claude2"},
            {"at": "2026-10-12T00:00:00Z", "role": "workers", "label": "default", "account_label": "codex2"},
            {"at": "2026-10-14T00:00:00Z", "role": "unit", "label": "default", "account_label": "claude3"},
            {"at": "2026-10-14T00:00:00Z", "role": "workers", "label": "default", "account_label": "codex3"},
        ]
        _ = roles.write_text("".join(json.dumps(entry) + "\n" for entry in evidence))
        records = [
            {**self.common(tool="claude", subject="units"), "kind": "requested", "from": "claude1",
             "to": "default", "why": "quota", "window": "unknown"},
            {**self.requested(), "from": "default", "to": "codex1"},
            {**self.common(), "kind": "room again", "label": "default"},
            {**self.common(), "at": "2026-10-14T00:00:00Z", "kind": "room again", "label": "default"},
        ]
        original = "".join(json.dumps(entry) + "\n" for entry in records).encode()
        _ = path.write_bytes(original)
        before_roles = roles.read_bytes()

        loaded = moves.read_moves()

        self.assertEqual([entry.get("to") for entry in loaded[:2]], ["claude2", "codex1"])
        self.assertEqual(loaded[1].get("from"), "codex2")
        self.assertEqual([entry.get("label") for entry in loaded[2:]], ["codex2", "codex3"])
        # Today's login must never change the meaning of a historical home alias.
        _ = (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "new@example.invalid"}}))
        notes = self.home / "rust/hanadocs/agents"
        notes.mkdir(parents=True)
        _ = (notes / "claude9.md").write_text("---\nlogin: new@example.invalid\n---\n")
        self.assertEqual(moves.read_moves(), loaded)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(roles.read_bytes(), before_roles)

    def test_legacy_home_without_historical_evidence_is_never_resolved_from_todays_login(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            {**self.common(tool="claude", subject="units"), "kind": "requested", "from": "claude1",
             "to": "default", "why": "quota", "window": "unknown"},
            {**self.requested(), "from": "default", "to": "codex1"},
            {**self.common(), "kind": "room again", "label": "default"},
        ]
        original = "".join(json.dumps(entry) + "\n" for entry in records).encode()
        _ = path.write_bytes(original)
        notes = self.home / "rust/hanadocs/agents"
        notes.mkdir(parents=True)
        (self.home / ".claude").mkdir()
        _ = (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "today@example.invalid"}}))
        _ = (notes / "claude9.md").write_text("---\nlogin: today@example.invalid\n---\n")
        codex = self.home / ".codex"
        codex.mkdir()
        claims = base64.urlsafe_b64encode(json.dumps({"email": "today@example.invalid"}).encode()).decode().rstrip("=")
        _ = (codex / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
        _ = (notes / "codex9.md").write_text("---\nlogin: today@example.invalid\n---\n")
        # Later role evidence cannot establish which login a home held yesterday.
        _ = path.with_name("roles.jsonl").write_text(json.dumps({
            "at": "2026-10-14T00:00:00Z", "role": "unit", "label": "default", "account_label": "claude9"}) + "\n")
        loaded = moves.read_moves()
        for entry, field, home in ((loaded[0], "to", self.home / ".claude"),
                                   (loaded[1], "from", self.home / ".codex"),
                                   (loaded[2], "label", self.home / ".codex")):
            value = entry.get(field)
            self.assertIsInstance(value, moves.HomeAccountUnresolved)
            assert isinstance(value, moves.HomeAccountUnresolved)
            self.assertEqual(value.home, home)
        from scripts.accounts import accounts
        rendered = "\n".join(accounts._move_status_lines(loaded, timezone.utc))  # pyright: ignore[reportPrivateUsage]
        self.assertIn("home account unresolved", rendered)
        self.assertNotIn("default", rendered)
        self.assertEqual(path.read_bytes(), original)

    def test_historical_source_uses_the_move_login_and_ignores_stale_shutdown_state(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        notes = self.home / "rust/hanadocs/agents"
        notes.mkdir(parents=True)
        _ = (notes / "claude2.md").write_text("---\nlogin: source@example.invalid\n---\n")
        _ = (notes / "claude3.md").write_text("---\nlogin: later@example.invalid\n---\n")
        configuration = worker_names.migrated_accounts_state(self.home).file
        configuration.parent.mkdir(parents=True, exist_ok=True)
        _ = configuration.write_text(json.dumps({"home_cutovers": [{"at": "2026-10-14T00:00:00Z",
            "label": "claude3", "login": "later@example.invalid"}]}))
        record = self.home / ".local/state/shutdown/session.json"
        record.parent.mkdir(parents=True)
        _ = record.write_text(json.dumps({"request_id": "attempt", "login": "later@example.invalid",
            "source_label": "default", "session": {"config_dir": str(self.home / ".claude")}, "target": "default"}))
        original = json.dumps({**self.common(tool="claude"), "request_id": "attempt", "kind": "requested",
            "from": "default", "to": "default", "login": "source@example.invalid", "window": "unknown", "why": "fixture"}) + "\n"
        _ = path.write_text(original)
        loaded = moves.read_moves()
        self.assertEqual(loaded[0].get("from"), "claude2")
        self.assertEqual(loaded[0].get("to"), "claude3")
        self.assertEqual(path.read_text(), original)

    def test_superseded_home_role_evidence_leaves_later_legacy_moves_unresolved(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        roles = path.with_name("roles.jsonl")
        assignments = [
            {"at": "2026-10-11T00:00:00Z", "role": "workers", "label": "default", "account_label": "codex2"},
            {"at": "2026-10-12T00:00:00Z", "role": "workers", "label": "codex3"},
        ]
        _ = roles.write_text("".join(json.dumps(row) + "\n" for row in assignments))
        entries = [{**self.requested(), "to": "default"},
                   {**self.common(), "kind": "room again", "label": "default"}]
        original = "".join(json.dumps(entry) + "\n" for entry in entries).encode()
        _ = path.write_bytes(original)
        role_bytes = roles.read_bytes()
        loaded = moves.read_moves()
        for entry, field in ((loaded[0], "to"), (loaded[1], "label")):
            value = entry.get(field)
            self.assertIsInstance(value, moves.HomeAccountUnresolved)
            assert isinstance(value, moves.HomeAccountUnresolved)
            self.assertEqual(value.home, self.home / ".codex")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(roles.read_bytes(), role_bytes)

    def test_codex_home_cutover_resolves_only_earlier_moves_and_never_uses_claude_evidence(self) -> None:
        configuration = worker_names.legacy_accounts_state(self.home).file
        configuration.parent.mkdir(parents=True)
        evidence = {"home_cutovers": [
            {"at": "2026-10-12T00:00:00Z", "label": "claude4", "login": "claude@example.invalid"},
            {"at": "2026-10-14T00:00:00Z", "label": "codex2", "login": "codex@example.invalid"},
        ]}
        _ = configuration.write_text(json.dumps(evidence))
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        records: list[dict[str, object]] = [
            {**self.requested(), "from": "~/.codex", "to": "codex1"},
            {**self.requested(), "move_id": "absolute-home", "from": "codex1", "to": str(self.home / ".codex")},
            {**self.common(), "kind": "room again", "label": "~/.codex"},
            {**self.common(), "at": "2026-10-14T00:00:00Z", "kind": "room again", "label": "~/.codex"},
            {**self.common(), "at": "2026-10-15T00:00:00Z", "kind": "room again", "label": "~/.codex"},
            {**self.common(tool="claude"), "kind": "room again", "label": "~/.claude"},
        ]
        original = "".join(json.dumps(entry) + "\n" for entry in records)
        _ = path.write_text(original)
        config_before = configuration.read_bytes()
        loaded = moves.read_journal()
        self.assertEqual(loaded[0].get("from"), "codex2")
        self.assertEqual(loaded[1].get("to"), "codex2")
        self.assertEqual(loaded[2].get("label"), "codex2")
        replay = moves.read_replay_evidence()
        self.assertIsInstance(replay, moves.MoveReplayEvidence)
        assert isinstance(replay, moves.MoveReplayEvidence)
        self.assertEqual(list(replay.entries), loaded)
        for entry, home in ((loaded[3], self.home / ".codex"), (loaded[4], self.home / ".codex"),
                            (loaded[5], self.home / ".claude")):
            unresolved = entry.get("label")
            self.assertIsInstance(unresolved, moves.HomeAccountUnresolved)
            assert isinstance(unresolved, moves.HomeAccountUnresolved)
            self.assertEqual(unresolved.home, home)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(configuration.read_bytes(), config_before)
        migrated = worker_names.migrate_accounts_state()
        self.assertEqual(moves.read_journal(), loaded)
        self.assertEqual(migrated.file.read_bytes(), config_before)
        self.assertFalse(configuration.exists())

    def test_codex_home_spelling_without_a_cutover_remains_unresolved_despite_todays_login(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        original = json.dumps({**self.requested(), "from": "~/.codex"}) + "\n"
        _ = path.write_text(original)
        notes = self.home / "notes"
        notes.mkdir()
        _ = (notes / "codex9.md").write_text("---\nlogin: current@example.invalid\n---\n")
        home = self.home / ".codex"
        home.mkdir()
        claims = base64.urlsafe_b64encode(json.dumps({"email": "current@example.invalid"}).encode()).decode().rstrip("=")
        _ = (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
        with patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes)}):
            loaded = moves.read_moves()
        unresolved = loaded[0].get("from")
        self.assertIsInstance(unresolved, moves.HomeAccountUnresolved)
        assert isinstance(unresolved, moves.HomeAccountUnresolved)
        self.assertEqual(unresolved.home, home)
        self.assertEqual(path.read_text(), original)

    def test_request_alone_never_implies_confirmation(self) -> None:
        requested = self.requested()
        moves.append_move(requested)
        self.assertEqual(moves.read_moves(), [requested])

    def test_automatic_requests_preserve_rule_reason_and_cause_alongside_older_causes(self) -> None:
        legacy = self.requested()
        _ = legacy.pop("cause")
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(legacy) + "\n")
        automatic = cast(moves.RequestedMove, cast(object, {
            **self.requested(), "move_id": "automatic-transition", "cause": "auto", "why": "auto: units-low"}))
        moves.append_move(automatic)
        self.assertEqual([(entry.get("cause"), entry.get("why")) for entry in moves.read_moves()],
                         [("refusal", "quota refusal"), ("auto", "auto: units-low")])
        self.assertEqual(json.loads(path.read_text().splitlines()[1])["cause"], "auto")


    def test_hand_and_refusal_causes_survive_storage_and_legacy_requests_read_as_refusals(self) -> None:
        legacy = self.requested()
        _ = legacy.pop("cause")
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(legacy) + "\n")
        for cause in ("by hand", "refusal", "credits off"):
            entry = {**legacy, "move_id": cause, "cause": cause}
            moves.append_move(cast(moves.RequestedMove, cast(object, entry)))
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual([entry.get("cause") for entry in requests],
                         ["refusal", "by hand", "refusal", "credits off"])

    def test_malformed_optional_request_ids_are_skipped_while_legacy_and_numbered_attempts_remain_readable(self) -> None:
        legacy = self.requested()
        attempt: moves.RequestedMove = {**legacy, "move_id": "group-transition", "request_id": "attempt-one"}
        invalid_ids: tuple[object, ...] = ([], "", None, 7)
        entries: list[object] = [legacy, *({**legacy, "request_id": value} for value in invalid_ids), attempt]
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        original = "".join(json.dumps(entry) + "\n" for entry in entries).encode()
        _ = path.write_bytes(original)
        self.assertEqual(moves.read_moves(), [legacy, attempt])
        self.assertEqual(path.read_bytes(), original)

    def test_routing_variants_validate_without_account_move_identity(self) -> None:
        common: dict[str, object] = {"at": "2026-10-13T12:00:00Z", "tool": "codex",
            "fallback_at": "2026-10-13T11:00:00+00:00", "owner": "codex2"}
        variants: list[dict[str, object]] = [
            {**common, "kind": "routed to claude", "cause": "refusal", "why": "Codex refused work for quota", "moved": ["direct"]},
            {**common, "kind": "routed back", "restored": ["direct"], "kept": []},
            {**common, "kind": "routing not restored", "outcome": "partial",
             "restored": ["direct"], "kept": [], "failed": ["fix (unreadable)"]},
        ]
        for entry in variants:
            with self.subTest(kind=entry["kind"]):
                self.assertTrue(moves._valid(entry))  # pyright: ignore[reportPrivateUsage]
                for extra in ({"move_id": "not-a-move"}, {"subject": "workers"}):
                    self.assertFalse(moves._valid({**entry, **extra}))  # pyright: ignore[reportPrivateUsage]
                missing = dict(entry)
                _ = missing.pop("fallback_at")
                self.assertFalse(moves._valid(missing))  # pyright: ignore[reportPrivateUsage]
        missing_move_id = dict(self.requested())
        _ = missing_move_id.pop("move_id")
        self.assertFalse(moves._valid(missing_move_id))  # pyright: ignore[reportPrivateUsage]

    def test_mixed_journal_separates_routing_and_preserves_unresolved_historical_accounts(self) -> None:
        routing: moves.RoutedToClaude = {"kind": "routed to claude", "at": self.common()["at"],
            "tool": "codex", "fallback_at": "2026-10-13T11:00:00Z", "owner": "codex2",
            "cause": "refusal", "why": "Codex refused work for quota", "moved": ["direct"]}
        accounts: list[moves.MoveEntry] = [self.requested(),
            moves.ConfirmedMove(**self.common(), kind="confirmed", home="/temporary/codex2"),
            moves.WaitedMove(**self.common(), kind="waited", window="five_hour", reset="2026-10-13T12:19:00Z"),
            moves.NoRoomMove(**self.common(), kind="no room", earliest_reset="2026-10-15T12:00:00Z")]
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        raw: list[object] = []
        for entry in accounts:
            raw.extend((entry, routing))
        raw.append({**self.requested(), "move_id": "old-home", "from": "default"})
        original = "".join(json.dumps(entry) + "\n" for entry in raw).encode()
        _ = path.write_bytes(original)
        loaded = moves.read_moves()
        self.assertEqual([entry["kind"] for entry in loaded],
                         ["requested", "confirmed", "waited", "no room", "requested"])
        self.assertIsInstance(loaded[-1].get("from"), moves.HomeAccountUnresolved)
        self.assertEqual(len(moves.read_journal()), len(raw))
        self.assertEqual(path.read_bytes(), original)

    def test_routing_writes_once_per_kind_and_fallback_without_resolving_unknown_owner(self) -> None:
        entry: moves.RoutedToClaude = {"kind": "routed to claude", "at": self.common()["at"],
            "tool": "codex", "fallback_at": "2026-10-13T11:00:00Z", "owner": "unknown",
            "cause": "credits off", "why": "credits off", "moved": ["direct", "fix"]}
        moves.append_routing(entry)
        moves.append_routing(entry)
        recovery: moves.RoutedBack = {"kind": "routed back", "at": "2026-10-13T13:00:00Z",
            "tool": "codex", "fallback_at": entry["fallback_at"], "owner": "unknown",
            "restored": ["direct"], "kept": ["fix"]}
        moves.append_routing(recovery)
        moves.append_routing(recovery)
        self.assertEqual(len(moves.store_file().read_text().splitlines()), 2)
        self.assertEqual(moves.read_moves(), [])
        self.assertEqual([entry["kind"] for entry in moves.read_journal()], ["routed to claude", "routed back"])
        with self.assertRaises(ValueError):
            moves.append_routing({**entry, "owner": "default"})

    def test_reader_skips_malformed_lines_and_keeps_later_valid_transitions(self) -> None:
        first = moves.WaitedMove(**self.common(), kind="waited", window="five_hour", reset="2026-10-13T12:19:00+00:00")
        last = moves.WaitEndedMove(**self.common(), kind="wait ended")
        moves.append_move(first)
        path = self.home / ".local/state/accounts/moves.jsonl"
        with path.open("a", encoding="utf-8") as output:
            for invalid in ("{broken", "null", "[]", "{}", '{"kind":"imaginary"}',
                            json.dumps({**first, "at": 7}), json.dumps({**first, "reset": []})):
                _ = output.write(invalid + "\n")
        moves.append_move(last)
        self.assertEqual(moves.read_moves(), [first, last])

    def test_unknown_request_reset_is_absent_and_empty_reset_is_malformed(self) -> None:
        requested = self.requested()
        self.assertNotIn("reset", requested)
        moves.append_move(requested)
        self.assertEqual(moves.read_moves(), [requested])
        with moves.store_file().open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps({**requested, "reset": ""}) + "\n")
        self.assertEqual(moves.read_moves(), [requested])

    def test_malformed_confirmation_does_not_suppress_valid_confirmation(self) -> None:
        entry = moves.ConfirmedMove(**self.common(), kind="confirmed", home="/temporary/codex2", worker="worker-a")
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({**entry, "at": "invalid"}) + "\n")
        moves.append_move(entry)
        self.assertEqual(moves.read_moves(), [entry])
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_missing_journal_is_empty_and_reading_creates_nothing(self) -> None:
        self.assertEqual(moves.read_moves(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_concurrent_writers_keep_complete_entries_for_all_workers(self) -> None:
        entries = [moves.ConfirmedMove(**self.common(), kind="confirmed", home="/temporary/codex2", worker=f"worker-{index}")
                   for index in range(40)]
        with ThreadPoolExecutor(max_workers=8) as workers:
            _ = list(workers.map(moves.append_move, entries))
        observed = moves.read_moves()
        self.assertEqual(len(observed), len(entries))
        self.assertCountEqual(observed, entries)
        path = self.home / ".local/state/accounts/moves.jsonl"
        self.assertEqual(len(path.read_text().splitlines()), len(entries))

    def test_legacy_move_names_keep_identity_and_later_appends_on_the_same_inode(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        requested = {**self.requested(), "subject": "seats"}
        waited = {**self.common(), "subject": "seats", "kind": "waited", "window": "weekly",
                  "reset": "2026-10-14T12:00:00+00:00"}
        confirmed = {**self.common(), "subject": "seats", "kind": "confirmed",
                     "home": "/temporary/codex2", "seat": "impl", "run": "run-42"}
        _ = path.write_text(json.dumps(requested) + "\ninvalid JSON\n" + json.dumps(waited) + "\n")
        inode = path.stat().st_ino
        with path.open("a", encoding="utf-8") as earlier_writer:
            loaded = moves.read_moves()
            self.assertEqual([entry["subject"] for entry in loaded], ["workers", "workers"])
            self.assertEqual([entry["move_id"] for entry in loaded], ["transition-1", "transition-1"])
            self.assertEqual(loaded[0]["at"], requested["at"])
            self.assertEqual(loaded[1].get("reset"), waited["reset"])
            fcntl.flock(earlier_writer.fileno(), fcntl.LOCK_EX)
            _ = earlier_writer.write(json.dumps(confirmed) + "\n")
            earlier_writer.flush()
            fcntl.flock(earlier_writer.fileno(), fcntl.LOCK_UN)
            loaded = moves.read_moves()
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(loaded[-1].get("worker"), "impl")
        self.assertEqual(loaded[-1].get("run"), "run-42")
        self.assertNotIn("seat", loaded[-1])
        self.assertIn("invalid JSON\n", path.read_text())
        unchanged = path.stat().st_mtime_ns
        self.assertEqual(moves.read_moves(), loaded)
        self.assertEqual(path.stat().st_mtime_ns, unchanged)

    def test_a_partial_worker_name_conversion_recovers_all_history_on_rerun(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        original = (json.dumps({**self.requested(), "subject": "seats"}) + "\ninvalid JSON\n"
                    + json.dumps({"role": "seats", "label": "codex2"}) + "\n")
        migrate = worker_names.migrate_locked_journal
        for failure in (OSError("disk full"), KeyboardInterrupt("stopped during write")):
            with self.subTest(failure=type(failure).__name__):
                _ = path.write_text(original)
                inode = path.stat().st_ino

                def interrupted(source: TextIO, journal: Path) -> list[str]:
                    write = source.write

                    def partial_write(text: str) -> int:
                        _ = write(text[:70])
                        source.flush()
                        raise failure

                    with patch.object(source, "write", side_effect=partial_write):
                        return migrate(source, journal)

                with patch.object(worker_names, "migrate_locked_journal", side_effect=interrupted):
                    with self.assertRaises(type(failure)):
                        _ = worker_names.role_history_lines(path)
                self.assertNotEqual(path.read_text(), original)
                lines = worker_names.role_history_lines(path)
                self.assertEqual(len(lines), 3)
                self.assertEqual(json.loads(lines[0]), {**self.requested(), "subject": "workers"})
                self.assertEqual(lines[1], "invalid JSON\n")
                self.assertEqual(json.loads(lines[2]), {"role": "workers", "label": "codex2"})
                self.assertEqual(path.read_text(), "".join(lines))
                self.assertEqual(path.stat().st_ino, inode)
                self.assertFalse(path.with_name(f".{path.name}.workers").exists())
                self.assertFalse(path.with_name(f".{path.name}.tmp").exists())

    def test_confirmation_deduplicates_old_names_before_validation_and_keeps_other_workers(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        confirmed = {**self.common(), "subject": "seats", "kind": "confirmed",
                     "home": "/temporary/codex2", "seat": "impl", "run": "run-42"}
        _ = path.write_text(json.dumps(confirmed) + "\n")
        current = moves.ConfirmedMove(**self.common(), kind="confirmed", home="/temporary/codex2",
                                      worker="impl", run="run-42")
        moves.append_move(current)
        moves.append_move({**current, "worker": "test"})
        moves.append_move({**current, "run": "run-43"})
        self.assertEqual(moves.read_moves(), [current, {**current, "worker": "test"}, {**current, "run": "run-43"}])

    def test_old_role_history_keeps_historical_login_evidence_and_reads_later_old_appends(self) -> None:
        path = moves.store_file()
        path.parent.mkdir(parents=True)
        roles = path.with_name("roles.jsonl")
        evidence = {"at": "2026-10-12T00:00:00Z", "role": "seats", "label": "default", "account_label": "codex2"}
        _ = roles.write_text(json.dumps(evidence) + "\n")
        _ = path.write_text(json.dumps({**self.requested(), "from": "default"}) + "\n")
        inode = roles.stat().st_ino
        with roles.open("a", encoding="utf-8") as earlier_writer:
            self.assertEqual(moves.read_moves()[0].get("from"), "codex2")
            self.assertEqual(json.loads(roles.read_text())["role"], "workers")
            fcntl.flock(earlier_writer.fileno(), fcntl.LOCK_EX)
            _ = earlier_writer.write(json.dumps({**evidence, "at": "2026-10-13T00:00:00Z", "account_label": "codex3"}) + "\n")
            earlier_writer.flush()
            fcntl.flock(earlier_writer.fileno(), fcntl.LOCK_UN)
            self.assertEqual(moves.read_moves()[0].get("from"), "codex3")
        self.assertEqual(roles.stat().st_ino, inode)
        unchanged = roles.stat().st_mtime_ns
        self.assertEqual(moves.read_moves()[0].get("from"), "codex3")
        self.assertEqual(roles.stat().st_mtime_ns, unchanged)


class WorkerGroupPendingTests(StaffTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.stop_requests: list[str] = []
        self.failed_worker: str = ""

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root / "runs"))
        _ = self.enterContext(patch.object(unit_runs, "FORMER_RUN_ROOT", self.root / "former-runs"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"UNIT_RUN_DIR": "", "PLAN_DELEGATE_BOARD_DIR": ""})))
        home = Path(os.environ["HOME"])
        home.mkdir(parents=True, exist_ok=True)
        _ = self.enterContext(scratch_account_home(home, {"XDG_STATE_HOME": str(home / "state")}, clear=False))
        Path(os.environ["NOTIFIER_SESSIONS_DIR"]).mkdir(parents=True, exist_ok=True)
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
        create_claude_account("claude1", "claude@example.invalid")
        write_claude_move_credentials(accounts.account_dir("claude1"))
        notes = note_file.notes_dir()
        _ = (notes / note_file.note_name("codex1")).write_text("---\nlogin: codex@example.invalid\n---\n")
        binary = self.root / "bin"
        binary.mkdir(exist_ok=True)
        codex = binary / "codex"
        _ = codex.write_text("#!" + sys.executable + "\n" +
            "import json, sys\nfor line in sys.stdin:\n"
            + "    request = json.loads(line)\n"
            + "    if 'id' in request:\n"
            + "        print(json.dumps({'id': request['id'], 'result': {}}), flush=True)\n")
        codex.chmod(0o700)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")})))
        self.assertEqual(accounts.setup("codex1"), [])
        write_codex_auth(home / ".codex1", "codex@example.invalid")
        report = agent_accounts.Report("Codex", email="codex@example.invalid",
            quotas=[agent_accounts.Quota("Weekly", 80, datetime.now(timezone.utc) + timedelta(days=1))])
        _ = self.enterContext(patch.object(accounts, "_codex_live", return_value=report))
        self.stop_requests.clear()
        self.failed_worker = ""
        patches = [
            cast(object, self.enterContext(patch.object(pane_moves, "_move_locked", side_effect=self.stop_worker))),
            cast(object, self.enterContext(patch.object(worker_panes, "worker_run", return_value=self.root / "pane-run"))),
        ]
        self.addCleanup(patches.clear)
        _ = self.enterContext(patch.object(accounts, "SCRIPTS", self.root / "no-launchers"))
        _ = self.enterContext(patch.object(herdr, "Herdr", autospec=True))
        _ = self.enterContext(patch.object(worker_panes, "observe", side_effect=self.stopped_workers))

    @staticmethod
    def stopped_workers(parent: staff.StaffId, record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
        return [worker_panes.StoppedWorker(row, "fixture-pane", "fixture-terminal")
                for row in record.find(kind="worker", parent=parent)]

    def stop_worker(self, move: pane_moves.WorkerMove,
                    hold: worker_panes.WorkerLockHold) -> accounts.SessionMoveOutcome:
        del hold
        self.stop_requests.append(move.row.id)
        if move.row.id == self.failed_worker:
            return accounts.SessionMoveRefused(move.row.id, "source process could not stop")
        return stop_results.ResumePending(move.row.id, move.target, "destination is not ready")

    def worker(self, name: str, family: Literal["claude", "codex"]) -> tuple[staff.StaffRow, Path]:
        owner = fixture_member("showrunner", name="history-owner")
        unit = fixture_member("unit", name="history-unit", parent=owner.id,
                              worktree=staff.PresentWorktree("natedev", self.root))
        backend = staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(Path(os.environ["HOME"]) / ".codex")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path.home() / ".claude")}):
            row = fixture_worker(name, unit.id, backend=backend)
        if isinstance(backend, staff.CodexBackend):
            transcript = backend.codex_home / "sessions" / f"{row.current_session}.jsonl"
            _ = transcript.rename(transcript.with_name("rollout-" + transcript.name))
        row = staff.set_worker_role(row.id, staff.KnownWorkerRole("impl"))
        run = self.root / "old-runs" / name
        run.mkdir(parents=True)
        write_text_atomic(run / "progress_history_state.json", json.dumps({"owner_staff_id": unit.id}))
        _ = staff.update_current_session(unit.current_session, staff.native_id(fixture_runtime_id("replacement director")))
        return row, run


    def test_account_moves_stop_fixed_workers_and_keep_pending_rows_in_both_families(self) -> None:
        for family in ("claude", "codex"):
            for target in ("codex1", "claude1"):
                with self.subTest(family=family, target=target):
                    self.stop_requests.clear()
                    row, run = self.worker("worker-" + family + target, family)
                    if target.startswith("codex"):
                        role_map.write_role_map(role_map.RoleMapChange("workers", target, "fixture selection", datetime.now(timezone.utc).isoformat()))
                    before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
                    result = accounts.move_workers(target, dry_run=True)
                    assert isinstance(result, accounts.GroupMoveDryRun)
                    same_family = target.startswith(family)
                    preview = f"would close its idle pane; the next assign resumes it on {target}"
                    self.assertEqual(result.lines, (f"{row.name} ({row.id}): {preview}",) if same_family else ())
                    if same_family:
                        self.assertIn(str(row.id), "\n".join(result.lines))
                        self.assertIn(target, "\n".join(result.lines))
                    self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(self.stop_requests, [])
                    inbox = session_staff.inbox_path(row.id)
                    inbox.parent.mkdir(parents=True, exist_ok=True)
                    write_text_atomic(inbox, '{"messages": ["held assignment"], "accepting_messages": true}')
                    reference = (run / "progress_history_state.json").read_bytes(), inbox.read_bytes()
                    saved = self.staff_file.read_bytes()
                    with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                        code = accounts.main(["move", "workers", target])
                    self.assertEqual(code, 1 if same_family else 0, output.getvalue() + errors.getvalue())
                    self.assertEqual(self.stop_requests, [row.id] if same_family else [])
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(self.staff_file.read_bytes(), saved)
                    self.assertEqual(((run / "progress_history_state.json").read_bytes(), inbox.read_bytes()), reference)
                    self.assertEqual(session_staff.worker_directory(staff.local_snapshot(), row.id), self.root)
                    lines = (output.getvalue() + errors.getvalue()).splitlines()
                    self.assertEqual(len(lines), 1 if same_family else 0, lines)
                    if same_family:
                        self.assertIn(str(row.id), lines[0])
                        self.assertIn(target, lines[0])
                        self.assertIn("pending", lines[0])
                    self.assertEqual(staff.retire(row.id), row)

    def test_one_failed_stop_reports_the_worker_and_keeps_other_moves_pending(self) -> None:
        for failure in ("stop", "locked"):
            with self.subTest(failure=failure):
                self.stop_requests.clear()
                failed, failed_run = self.worker("first-fails-" + failure, "claude")
                healthy, healthy_run = self.worker("second-works-" + failure, "claude")
                saved = {path: path.read_bytes() for run in (failed_run, healthy_run) for path in run.iterdir()}
                before = self.staff_file.read_bytes()
                self.failed_worker = failed.id
                lock_path = self.staff_file.parent / "locks" / f"{failed.id}.lock"
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                with lock_path.open("a") as lock:
                    if failure == "locked":
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                        code = accounts.main(["move", "workers", "claude1"])
                self.assertEqual(code, 1)
                self.assertEqual(set(self.stop_requests),
                                 {failed.id, healthy.id} if failure == "stop" else {healthy.id})
                self.assertEqual(len(self.stop_requests), 2 if failure == "stop" else 1)
                self.assertEqual(staff.by_id(failed.id), failed)
                self.assertEqual(staff.by_id(healthy.id), healthy)
                self.assertEqual(self.staff_file.read_bytes(), before)
                self.assertEqual({path: path.read_bytes() for run in (failed_run, healthy_run) for path in run.iterdir()}, saved)
                lines = (output.getvalue() + errors.getvalue()).splitlines()
                self.assertEqual(len(lines), 2, lines)
                failed_line = next(line for line in lines if str(failed.id) in line)
                healthy_line = next(line for line in lines if str(healthy.id) in line)
                self.assertIn("source process could not stop" if failure == "stop"
                              else "dispatch lock is held", failed_line)
                self.assertIn("pending", healthy_line)
                self.assertIn("claude1", healthy_line)
                _ = staff.retire(failed.id)
                _ = staff.retire(healthy.id)


if __name__ == "__main__":
    _ = unittest.main()
