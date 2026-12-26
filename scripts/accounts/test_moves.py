"""Move requests, outcomes and waits remain distinct in an append-only journal."""
from __future__ import annotations

import base64
import fcntl
import io
import json
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from inspect import stack
from itertools import product
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Literal, TextIO, cast, override
from unittest.mock import Mock, patch

from scripts.accounts.home_test_support import scratch_account_home
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.accounts import accounts, moves, next_moves, pane_moves, role_map, test_accounts, worker_names
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, worker_panes
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_models_registry import write_registry
from scripts.lib import file_lock, machines, models_registry, operation_deadline, process_start as process_probe, unit_runs
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import process_identity, session_records, sessions
from scripts.message.relay_identity import relay_senders_directory
from scripts.production import staff, session_staff
from scripts.production.staff_test_support import (
    StaffTestCase, fixture_member, fixture_worker, fixture_runtime_id,
)
from scripts.agents import inventory, member_account, member_launch, pane_record, remote, restart, set_model, stop_results, stop_resume, worker_lifecycle
from scripts.whoami import account, agent_accounts, note_file, quota_alert
from scripts.whoami.account_test_support import create_claude_account, write_codex_auth


if TYPE_CHECKING:
    from scripts.agents.test_worker_switch import WorkerSwitchCommandTests
    from scripts.accounts.test_stop_move import StopMoveTests


def set_test_account(label: str) -> None:
    """Change one family route in the scratch role map."""
    account = note_file.parse_account_label(label)
    assert isinstance(account, note_file.NumberedAccountLabel)
    path = checked_groups_file(role_map.groups_file())
    document = cast(dict[str, object], json.loads(path.read_text())) if path.exists() else {}
    routes = cast(dict[str, str], document.setdefault("test", {}))
    routes[account.tool] = account.label
    write_text_atomic(path, json.dumps(document))


@contextmanager
def old_pin_authority(arguments: tuple[str, ...]) -> Generator[None]:
    """Use the base commands and store only the flat pin on the older authority."""
    if arguments[0] == "member-move-claim":
        raise role_map.RemoteCommandRefused("accounts: invalid member move claim request")
    if "test-role" in arguments:
        raise role_map.RemoteCommandRefused("accounts: invalid member pin request")
    if arguments[0] != "member-pin-write":
        yield
        return
    write = cast(Callable[[Path, str], None], vars(moves)["write_text_atomic"])

    def write_flat(path: Path, text: str) -> None:
        document = cast(dict[str, object], json.loads(text))
        pins = cast(dict[str, dict[str, object]], document["member_pins"])
        _ = pins[arguments[1]].pop("families", None)
        write(path, json.dumps(document))

    with patch.object(moves, "write_text_atomic", new=write_flat):
        yield


class DirectorAccountMoveTests(unittest.TestCase):
    def test_an_account_move_keeps_claude_when_the_role_names_codex(self) -> None:
        from scripts.agents.test_stop_resume import StopResumeTests

        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind), ExitStack() as scope:
                case = set_up_fixture(scope.callback, StopResumeTests())
                native = case.entry["session_id"]
                machine = remote.local_machine()
                if kind == "unit":
                    lead = fixture_member("showrunner", name="lead").id
                    row = fixture_member(kind, name="alpha", parent=lead, runtime_id=native,
                                         worktree=staff.PresentWorktree(machine, case.root))
                else:
                    document = case.root / "production.md"
                    write_text_atomic(document, "# alpha\n")
                    _ = subprocess.run(["git", "init", "-q", str(case.root)], check=True, capture_output=True)
                    row = fixture_member(kind, name="alpha", runtime_id=native, doc=staff.LiveDoc(machine, document))
                _ = write_registry(case.root / "configuration/models.conf", {"roles": {kind: "codex:gpt-test:high"}}, update=True)
                pane_record.write("agents", case.entry)
                self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"),
                                 stop_resume.ClaudeUp(native, "w1:p2", "claude4"))
                command = shlex.split(cast(tuple[str, ...], case.start.call_args.args)[3])
                self.assertEqual(command[command.index("exec"):][:4], ["exec", "claude4", "--resume", native])
                # The command in the pane selects the model of the saved launch.
                launch = member_launch.configured_launch(row.id, worker_family="claude", resume_family="claude")
                self.assertEqual((launch.account.tool, launch.model), ("claude", "sonnet"))
                moved = staff.by_id(row.id)
                assert moved is not None
                self.assertEqual(moved.current_session, native)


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

    staff_file: Path = Path()

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.staff_file = home / "staff.json"
        _ = self.staff_file.write_text('{"schema": 2, "rows": []}', encoding="utf-8")
        _ = cast(object, self.enterContext(scratch_account_home(home, {
            "XDG_STATE_HOME": str(home / "state"), "STAFF_FILE": str(self.staff_file),
        }, clear=True)))
        _ = self.enterContext(redirect_stderr(io.StringIO()))

    def test_group_progress_retains_each_saved_staff_id(self) -> None:
        live = self.add_director("live")
        test = staff.StaffId("test-director")
        live_row = staff.local_snapshot().by_id(live)
        assert live_row is not None
        test_row = replace(live_row, id=test, current_session=test, name="test-director", kind="test_unit")
        members = tuple(moves.MoveMemberProgress(moves.MoveMember(identity, name), moves.MoveQueued(),
                                                 moves.MoveMemberKind.STAFF)
                        for identity, name in ((live, "i1716-live"), (test, test_row.name), ("missing", "i1716-missing")))
        progress = moves.MoveProgress("b" * 32, "units", "claude2", "", moves.MoveInitiator.CONSOLE,
                                      datetime.now(timezone.utc), members)
        with patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((live_row, test_row))):
            self.assertEqual(moves.group_move_members(progress), (live, test, "missing"))

    def add_director(self, name: str) -> staff.StaffId:
        identity = staff.native_id(fixture_runtime_id(name))
        parent_id = staff.native_id(fixture_runtime_id("i1716-gomez-4-parent-" + name))
        parent_kind = staff.admission_kind("showrunner", name)
        parent = staff.StaffRow(parent_id, parent_kind, "fixture-parent", staff.STAFF_ROOT,
                                current_session=parent_id)
        row = staff.StaffRow(identity, staff.admission_kind("unit", name), name, staff.ReportsTo(parent_id), current_session=identity,
                             unit_type=staff.UnitDetails("direct"))
        write_text_atomic(self.staff_file, json.dumps({"schema": 2, "rows": [parent.to_json(), row.to_json()]}))
        return identity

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

    def test_a_waiting_claim_that_loses_the_lock_removes_its_waiting_record(self) -> None:
        wait = self.hand_wait()
        _ = wait.stage(wait.batch_id, holder=moves.GroupLockHolder.QUOTA_CHECK.value)
        with patch.object(moves, "_take_for_hand_move", return_value=None):
            with moves.group_move_lock("units", wait=wait) as claim:
                self.assertIs(claim, file_lock.LockResult.BUSY)
        with self.assertRaises(FileNotFoundError):
            _ = moves.read_tracked_move(wait.batch_id)
        self.assertEqual(moves.read_move_progress(), ())


    def test_peer_profile_publication_uses_config_and_returns_no_receipt_on_timeout(self) -> None:
        folder = self.staff_file.parent / "private-config"
        folder.mkdir()
        _ = (folder / "accounts.conf").write_text("# whole: 1..\nprofile_publication.peer_timeout_seconds=3\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(folder)}),
              patch.object(machines, "other_machine", return_value="private-peer"),
              patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture", 3)) as read):
            self.assertIsNone(moves.read_profile_publication("fixture", "inputs", "preview"))
        self.assertEqual(read.call_args.kwargs["timeout"], 3)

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

    def test_live_latest_request_replaces_the_previous_generation(self) -> None:
        identity = self.add_director("director")
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude5"), name="director")
        path = moves.latest_request_path(identity)
        first = cast(object, json.loads(path.read_text())["generation"])
        read = Path.read_text
        reads: list[Path] = []

        def read_document(file: Path, encoding: str | None = None, errors: str | None = None,
                          newline: str | None = None) -> str:
            if file == path:
                reads.append(file)
            return read(file, encoding=encoding, errors=errors, newline=newline)

        with patch.object(Path, "read_text", new=read_document):
            moves.write_latest_request(identity, moves.LatestMoveRequest("b" * 32, "claude4"), name="director")
        with self.subTest(evidence="reads"):
            self.assertEqual(reads, [path])
        with self.subTest(evidence="content"):
            generation = cast(object, json.loads(path.read_text())["generation"])
            assert isinstance(generation, str)
            self.assertNotEqual(generation, first)
            self.assertRegex(generation, r"[a-f0-9]{32}\Z")
            self.assertEqual(json.loads(path.read_text()), {
                "request_id": "b" * 32, "target": "claude4", "name": "director", "native_session": identity, "generation": generation,
            })

    def test_live_latest_request_removal_ignores_a_non_string_generation(self) -> None:
        identity = self.add_director("director")
        batch = "a" * 32
        path = moves.latest_request_path(identity)
        write_text_atomic(path, json.dumps({
            "request_id": batch, "target": "claude4", "name": "director",
            "native_session": identity, "generation": 7,
        }))

        moves.remove_latest_request(identity, batch)

        self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)

    def test_live_drain_only_locks_requests_from_the_stopped_batch(self) -> None:
        identity = self.add_director("director")
        batch = "a" * 32
        unrelated = {
            fixture_runtime_id("other-group"): moves.LatestMoveRequest("b" * 32, "group:showrunners"),
            fixture_runtime_id("hand-move"): moves.LatestMoveRequest("c" * 32, "claude6"),
        }
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"), name="director")
        for native, request in unrelated.items():
            moves.write_latest_request(native, request, name="other session")
        request_path = moves.latest_request_path(identity)
        unrelated_paths = {moves.latest_request_path(native) for native in unrelated}
        at = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember(identity, "director"), moves.MoveQueued(),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", "claude5", "", moves.MoveInitiator.CONSOLE, at, (member,))
        moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        record = moves.read_tracked_move(batch)
        read = Path.read_text
        claim_lock = moves.claim_lock
        reads: list[Path] = []
        takes: list[int] = []

        def read_document(file: Path, encoding: str | None = None, errors: str | None = None,
                          newline: str | None = None) -> str:
            if file == request_path or file in unrelated_paths:
                reads.append(file)
            return read(file, encoding=encoding, errors=errors, newline=newline)

        @contextmanager
        def take_claim_lock() -> Generator[None]:
            with claim_lock():
                takes.append(len(reads))
                yield

        with (patch.object(Path, "read_text", new=read_document),
              patch.object(moves, "claim_lock", new=take_claim_lock)):
            moves.finish_stopped_group_batch(record, moves.GroupStopRequest("claude4", "", at))

        scanned = sorted([request_path, *unrelated_paths])
        with self.subTest(evidence="request reads"):
            self.assertEqual(reads, [*scanned, request_path])
        with self.subTest(evidence="claim lock takes"):
            self.assertEqual(takes, [len(scanned)])
        self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
        for native, request in unrelated.items():
            self.assertEqual(moves.read_latest_request(native), request)

    def test_live_drain_and_clear_use_the_base_admission_receipt(self) -> None:
        identity = self.add_director("director")
        batch, target = "a" * 32, "claude5"
        write_text_atomic(moves.latest_request_path(identity), json.dumps({
            "request_id": batch, "target": "group:units", "name": "director", "native_session": identity,
        }))
        saved = moves.read_latest_request(identity)
        assert isinstance(saved, moves.LatestMoveRequest)
        self.assertEqual(saved.generation, "")
        store = moves.store_file().parent
        receipt = store / "move-progress" / "admissions" / batch / moves.native_row_key(identity)
        write_text_atomic(receipt, json.dumps({"reference": identity, "identity": identity, "target": target}))
        (store / "member-move-claims").mkdir()
        at = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember(identity, "director"), moves.MemberMoving(at, target),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", target, "", moves.MoveInitiator.CONSOLE, at, (member,))
        stop_lines = cast(Callable[..., str], vars(accounts)["_stop_move_lines"])
        with record_move_files() as trace:
            self.assertIn("director: still resuming.", stop_lines(progress, "claude6", draining=True))
            failed = moves.MemberMoveFailed(at, timedelta(), "Fixture start failed.", target, stopped=True)
            finished = replace(progress, members=(replace(member, state=failed),))
            moves.finish_move_progress(moves.TrackedMove(finished, moves.own_claim_owner(), at))
            self.assertEqual(moves.clear_moves(batch), 1)
        request = moves.read_latest_request(identity)
        assert isinstance(request, moves.LatestMoveRequest)
        self.assertNotEqual(request.request_id, batch)
        self.assertEqual((request.target, request.explicit_group_scope), (target, True))
        self.assertTrue(trace.staff_reads)
        self.assertTrue(all(source == "local" for source, _caller in trace.staff_reads))

    def test_live_clear_reports_a_missing_admission_directory(self) -> None:
        identity = self.add_director("director")
        batch, target = "a" * 32, "claude5"
        receipts = moves.store_file().parent / "move-progress" / "admissions" / batch
        write_text_atomic(receipts / moves.native_row_key(identity), json.dumps({
            "reference": identity, "identity": identity, "target": target,
        }))
        at = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember(identity, "director"),
                                          moves.MemberMoved(at, timedelta(), "fixture", target),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", target, "", moves.MoveInitiator.CONSOLE, at, (member,))
        moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        rmdir = Path.rmdir

        def remove_directory(path: Path) -> None:
            if path == receipts:
                rmdir(path)
            rmdir(path)

        with (patch.object(Path, "rmdir", new=remove_directory), self.assertRaises(FileNotFoundError)):
            _ = moves.clear_moves(batch)
        self.assertEqual(moves.read_tracked_move(batch).ended, at)

    def test_clear_uses_local_receipts_when_test_authority_is_unavailable(self) -> None:
        for failure in ("unreachable", "timeout", "cleared"):
            with self.subTest(failure=failure):
                self.check_clear_with_unavailable_test_authority(failure)

    def check_clear_with_unavailable_test_authority(self, failure: str) -> None:
        live = self.add_director("director")
        name = "i1716-gomez-8-clear-" + failure
        test_member = staff.native_id(fixture_runtime_id(name))
        batch = test_member.replace("-", "")
        target = "claude5"
        moves.write_latest_request(live, moves.LatestMoveRequest(batch, "group:units"), name="director")
        directory = moves.store_file().parent / "move-progress"
        receipt = directory / "admissions" / batch / moves.native_row_key(live)
        write_text_atomic(receipt, json.dumps({"reference": live, "identity": live, "target": target}))
        at = datetime.now(timezone.utc)
        failed = moves.MemberMoveFailed(at, timedelta(), "Fixture resume pending.", target, stopped=True)
        members = tuple(moves.MoveMemberProgress(moves.MoveMember(identity, member_name), failed,
                                                 moves.MoveMemberKind.STAFF)
                        for identity, member_name in ((live, "director"), (test_member, name)))
        progress = moves.MoveProgress(batch, "units", target, "", moves.MoveInitiator.HAND, at, members)
        moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        cleared_elsewhere = False

        def peer(arguments: tuple[str, ...]) -> str:
            nonlocal cleared_elsewhere
            if arguments == ("member-move-claim", "read", live, batch):
                return ""
            self.assertEqual(arguments, ("member-move-claim", "read", test_member, batch))
            if failure == "cleared":
                with patch.object(role_map, "is_role_map_host", return_value=True):
                    self.assertEqual(moves.clear_moves(batch), 1)
                cleared_elsewhere = True
            if failure == "timeout":
                raise subprocess.TimeoutExpired("fixture-ssh", 0.01)
            raise OSError("Fixture authority is unavailable.")

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=peer)):
            removed = moves.clear_moves(batch)
        self.assertEqual(removed, 0 if cleared_elsewhere else 1)
        self.assertFalse(receipt.exists())
        self.assertEqual(moves.clear_moves(batch), 0)
        recovered = moves.read_latest_request(live)
        assert isinstance(recovered, moves.LatestMoveRequest), recovered
        self.assertEqual(recovered.target, target)

    def test_live_family_writes_preserve_the_other_pin_and_the_flat_reader(self) -> None:
        member = self.add_director("director")
        other = self.add_director("neighbor")
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.",
                                                          datetime.now(timezone.utc).isoformat()))
            path = checked_groups_file(role_map.groups_file())
            flat = {"group": "units", "selection": "claude1", "label": "claude2"}
            write_text_atomic(path, json.dumps({"units": "claude1", "member_pins": {member: flat, other: flat}}))
            self.assertEqual(moves.member_pin(member, "units", test_member=False), note_file.NumberedAccountLabel("claude", 2))
            writes: tuple[tuple[role_map.Role, str, moves.MemberPinAction, str], ...] = (
                ("workers", "codex3", moves.MemberPinAction.ROLLBACK, "codex3"),
                ("units", "claude4", moves.MemberPinAction.MOVE, "claude4"),
                ("workers", "codex2", moves.MemberPinAction.MOVE, "claude4"),
            )
            for group, target, action, active in writes:
                with self.subTest(group=group, target=target):
                    self.assertTrue(moves.pin_member(member, group, target, action=action, test_member=False))
                    pins = cast(dict[str, dict[str, object]], json.loads(path.read_text())["member_pins"])
                    self.assertEqual(pins[other], flat)
                    entry = pins[member]
                    self.assertEqual(entry["label"], active)
                    self.assertEqual({key: entry[key] for key in flat}, cast(dict[str, object], entry["families"])["codex" if active == "codex3" else "claude"])
                    role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude5", "Other group.",
                                                                  datetime.now(timezone.utc).isoformat()))
                    self.assertEqual(moves.member_pin(member, "units", test_member=False),
                                     note_file.NumberedAccountLabel("claude", 2 if target == "codex3" else 4))
                    codex = moves.member_pin(member, "workers", test_member=False)
                    self.assertEqual(codex, moves.FollowMemberGroup() if target == "codex2" else note_file.NumberedAccountLabel("codex", 3))

            self.assertTrue(moves.pin_member(member, "workers", "codex3", action=moves.MemberPinAction.ROLLBACK, test_member=False))
            document = cast(dict[str, object], json.loads(path.read_text()))
            live = cast(dict[str, dict[str, object]], document["member_pins"])
            legacy = {key: live[member][key] for key in flat}
            live[member] = legacy
            document["test_member_pins"] = {member: {"codex": {**legacy, "profile": True}}}
            write_text_atomic(path, json.dumps(document))
            self.assertEqual(moves.member_pin(member, "workers", test_member=False), note_file.NumberedAccountLabel("codex", 3))
            self.assertTrue(moves.pin_member(member, "workers", "codex2", test_member=False))
            self.assertEqual(moves.member_pin(member, "workers", test_member=False), moves.FollowMemberGroup())

    def test_one_remote_clear_keeps_other_families_directors_and_staged_pins(self) -> None:
        director = self.add_director("director")
        parent, unit = staff.local_snapshot().rows
        workers = tuple(staff.StaffRow(staff.StaffId(name), "worker", name, staff.ReportsTo(director),
                                       current_session=staff.StaffId(name))
                        for name in ("writer", "tester", "paused"))
        writer, tester, paused = workers
        record = staff.StaffSnapshot((parent, unit, *workers))
        calls: list[tuple[str, ...]] = []

        def serve(arguments: tuple[str, ...]) -> str:
            calls.append(arguments)
            with patch.object(role_map, "is_role_map_host", return_value=True):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return ""

        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(staff, "authority_snapshot", return_value=record)):
            for row in record.rows:
                self.assertTrue(moves.pin_member(row.id, moves.member_group(row), "claude2", test_member=False))
            self.assertTrue(moves.pin_member(writer.id, "workers", "codex3", test_member=False,
                                             action=moves.MemberPinAction.PROFILE))
            stage = moves.PausedProfilePin("a" * 32, stage=True)
            self.assertTrue(moves.pin_member(paused.id, "showrunners", "claude3", test_member=False, paused_profile=stage))
            path = checked_groups_file(role_map.groups_file())
            document = cast(dict[str, object], json.loads(path.read_text()))
            before = cast(dict[str, object], document["member_pins"])
            codex = role_map.member_family_pins(before[writer.id])["codex"]
            assert isinstance(codex, dict)
            document["test_member_pins"] = {tester.id: {"codex": {**cast(dict[str, object], codex), "profile": True}}}
            write_text_atomic(path, json.dumps(document))
            self.assertEqual(moves.member_pin(tester.id, "workers", test_member=False), moves.FollowMemberGroup())
            with (patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=serve), record_move_files() as trace):
                moves.clear_claude_worker_pins()
            self.assertEqual(len(calls), 1)
            saved, = trace.group_writes
            pins = cast(dict[str, object], saved["member_pins"])
            self.assertEqual(moves.member_pin(tester.id, "workers", test_member=False), moves.FollowMemberGroup())
            self.assertEqual(pins[paused.id], before[paused.id])
            self.assertEqual(moves.paused_profile_operation(paused.id, "showrunners"), stage.operation)
            for row in (writer, tester):
                self.assertEqual(moves.member_pin(row.id, "showrunners", test_member=False), moves.FollowMemberGroup())
            self.assertEqual(moves.member_pin(writer.id, "workers", test_member=False), note_file.NumberedAccountLabel("codex", 3))
            for row in (unit, parent):
                self.assertEqual(moves.member_pin(row.id, moves.member_group(row), test_member=False),
                                 note_file.NumberedAccountLabel("claude", 2))
            with record_move_files() as repeated:
                moves.clear_claude_worker_pins()
            self.assertEqual(repeated.group_writes, [])

    def test_an_incomplete_record_clears_only_the_workers_it_names(self) -> None:
        director = self.add_director("director")
        known, missing = staff.StaffId("known"), staff.StaffId("missing")
        row = staff.StaffRow(known, "worker", "known", staff.ReportsTo(director), current_session=known)
        record = staff.StaffSnapshot((row,), completeness=staff.StaffCompleteness.INCOMPLETE)
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(staff, "authority_snapshot", return_value=record)):
            for member in (known, missing):
                self.assertTrue(moves.pin_member(member, "showrunners", "claude2", test_member=False))
            moves.clear_claude_worker_pins()
            self.assertEqual(moves.member_pin(known, "showrunners", test_member=False), moves.FollowMemberGroup())
            self.assertEqual(moves.member_pin(missing, "showrunners", test_member=False),
                             note_file.NumberedAccountLabel("claude", 2))

    def test_live_pin_write_validates_the_pin_store_before_the_workers_account(self) -> None:
        identity = self.add_director("director")
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.",
                                                          datetime.now(timezone.utc).isoformat()))
            path = checked_groups_file(role_map.groups_file())
            malformed = '{"member_pins": []}'
            write_text_atomic(path, malformed)
            with (redirect_stderr(io.StringIO()) as errors,
                  patch.object(worker_names, "read_accounts_document", wraps=worker_names.read_accounts_document) as read):
                self.assertEqual(accounts.main(["member-pin-write", identity, "workers", "codex1"]), 2)
            self.assertEqual(errors.getvalue(), f"accounts: {path}: member_pins must contain an object\n")
            read.assert_not_called()
            self.assertEqual(path.read_text(), malformed)

    def test_remote_admission_releases_the_lock_and_rejects_a_replaced_generation(self) -> None:
        name = "i1716-gomez-4-remote-director"
        identity = fixture_runtime_id(name)
        batch = "a" * 32
        request = moves.LatestMoveRequest(batch, "group:units")
        moves.write_latest_request(identity, request, name=name)
        fence = moves.read_group_admission_fence(batch, identity, identity, "")
        with moves.group_signal_fence("units"):
            path = moves.store_file().parent / "move-progress" / "stops" / "units.signal-fence.lock"
            self.assertIs(file_lock.take_exclusive(path), file_lock.LockResult.BUSY)

        def check_host(arguments: tuple[str, ...]) -> str:
            self.assertEqual(arguments, ("group-move-check", "units", batch, batch))
            lock = file_lock.take_exclusive(moves.store_file().parent / "move-progress" / "stops" / "units.signal-fence.lock")
            assert isinstance(lock, file_lock.ExclusiveLock)
            try:
                moves.write_latest_request(identity, moves.LatestMoveRequest("b" * 32, "group:units"),
                                           name=name)
                moves.write_latest_request(identity, request, name=name)
            finally:
                lock.release()
            return ""

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=check_host)):
            accounts.check_remote_group_admission(moves.SelectedGroupMove("units", batch), batch)
            with self.assertRaisesRegex(moves.GroupAdmissionClosed, "no longer owns"):
                moves.check_group_admission_fence(fence)

    def test_group_admission_survives_loss_of_the_recovery_receipt(self) -> None:
        name = "i1716-gomez-4-admitted-director"
        identity = self.add_director(name)
        batch, later = "a" * 32, "b" * 32
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"), name=name)
        fence = moves.read_group_admission_fence(batch, identity, identity, "first selection")

        make_directory = Path.mkdir

        def exit_before_receipt(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
            if path.name == batch:
                raise SystemExit("Fixture exit before receipt.")
            make_directory(path, mode, parents, exist_ok)

        with (patch.object(Path, "mkdir", exit_before_receipt),
              self.assertRaisesRegex(SystemExit, "Fixture exit before receipt")):
            _ = moves.admit_group_member(fence, "claude2")
        recovered = moves.native_group_claim(identity, identity)
        assert isinstance(recovered, moves.MemberMoveClaim)
        retry_fence = moves.read_group_admission_fence(batch, identity, identity, "first selection")
        self.assertIs(moves.admit_group_member(retry_fence, "claude3"), moves.NoAdmittedMemberMove.NONE)

        at = datetime.now(timezone.utc)
        failed = moves.MemberMoveFailed(at, timedelta(), "Fixture move ended before the receipt.", "claude2", stopped=True)
        member = moves.MoveMemberProgress(moves.MoveMember(identity, name), failed, moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", "claude2", "", moves.MoveInitiator.CONSOLE, at, (member,))
        moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        self.assertEqual(moves.clear_moves(batch), 1)
        self.assertEqual(moves.group_admission_target(batch, identity, member=identity), "claude2")
        recovery = moves.read_latest_request(identity)
        assert isinstance(recovery, moves.LatestMoveRequest)
        self.assertEqual(recovery.request_id, batch)
        self.assertEqual((recovery.target, recovery.explicit_group_scope), ("claude2", True))
        self.assertEqual(moves.group_member_admissions(batch, members=(identity,)), {
            identity: moves.GroupMemberAdmission(identity, identity, "claude2"),
        })
        pending = moves.LatestMoveRequest(later, "group:units")
        moves.write_latest_request(identity, pending, name=name)
        self.assertEqual(moves.group_admission_target(batch, identity, member=identity), "claude2")
        later_fence = moves.read_group_admission_fence(later, identity, identity, "")
        next_claim = moves.admit_group_member(later_fence, "claude3")
        assert isinstance(next_claim, moves.MemberMoveClaim)
        self.assertEqual(next_claim.request.operation, later)

        self.assertFalse(moves.finish_member_move(staff.StaffId(identity), recovered))
        self.assertTrue(moves.finish_member_move(staff.StaffId(identity), next_claim))
        moves.remove_latest_request(identity, batch)
        self.assertEqual(moves.read_latest_request(identity), pending)

    def test_profile_group_releases_claims_under_one_lock_and_preserves_pending_moves(self) -> None:
        members = [staff.StaffId(fixture_runtime_id(f"i1716-gomez-10-claim-{number}")) for number in range(4)]
        request = moves.MemberMoveRequest("switch group", "fixture revision", "codex2", moves.ProfileFamilyMove.SWITCH)
        later = moves.MemberMoveRequest("later account move", "later revision", "codex1")
        ordinary = replace(later, operation="ordinary account move")
        for member in members[:-1]:
            _ = moves.queue_member_move(member, request)
            self.assertIsInstance(moves.admit_member_move(member, request, request.revision), moves.MemberMoveClaim)
            _ = moves.queue_member_move(member, later)
        _ = moves.queue_member_move(members[-1], ordinary)
        ordinary_claim = moves.admit_member_move(members[-1], ordinary, ordinary.revision)
        assert isinstance(ordinary_claim, moves.MemberMoveClaim)
        _ = moves.queue_member_move(members[-1], later)
        expected = dict.fromkeys(members[:3], request)
        changed = {**expected, members[2]: replace(request, revision="another revision")}
        before = [moves.read_member_move_claims(member) for member in members]
        claim_lock = moves.claim_lock
        activity: list[str] = []
        locked = False

        @contextmanager
        def record_lock() -> Generator[None]:
            nonlocal locked
            self.assertFalse(locked)
            with claim_lock():
                locked = True
                activity.append("lock")
                try:
                    yield
                finally:
                    locked = False
                    activity.append("unlock")

        def record_write(path: Path, value: str, *, new_file_mode: int) -> None:
            self.assertTrue(locked)
            activity.append(path.name)
            write_text_atomic(path, value, new_file_mode=new_file_mode)

        with (patch.object(moves, "claim_lock", side_effect=record_lock),
              patch.object(moves, "write_text_atomic", side_effect=record_write)):
            with self.assertRaisesRegex(ValueError, "group profile switch claim changed"):
                moves.finish_profile_switch_group(changed)
            self.assertEqual(activity, ["lock", "unlock"])
            self.assertEqual([moves.read_member_move_claims(member) for member in members], before)
            activity.clear()
            moves.finish_profile_switch_group(expected)
            self.assertEqual(activity, ["lock", *(moves.native_row_key(member) for member in members[:3]), "unlock"])

        for member, saved in zip(members[:3], before):
            self.assertEqual(moves.read_member_move_claims(member), replace(saved, admitted=moves.NoAdmittedMemberMove.NONE))
        self.assertEqual(moves.read_member_move_claims(members[-1]), before[-1])
        self.assertTrue(moves.finish_member_move(members[-1], ordinary_claim))
        self.assertEqual(moves.read_member_move_claims(members[-1]),
                         replace(before[-1], admitted=moves.NoAdmittedMemberMove.NONE))
        newer = moves.admit_member_move(members[0], later, later.revision)
        assert isinstance(newer, moves.MemberMoveClaim), newer
        moves.finish_profile_switch_group(expected)
        self.assertEqual(moves.read_member_move_claims(members[0]).admitted, newer)

    def test_replace_admitted_member_move_request_checks_the_claim_generation(self) -> None:
        member = staff.StaffId(fixture_runtime_id("i1716-gomez-15-deferred-claim"))
        request = moves.MemberMoveRequest("switch group", "fixture revision", "codex2", moves.ProfileFamilyMove.SWITCH)
        deferred = replace(request, operation="deferred switch")
        pending = moves.MemberMoveRequest("later account move", "later revision", "codex1")
        _ = moves.queue_member_move(member, request)
        original = moves.admit_member_move(member, request, request.revision, source_account="claude2")
        assert isinstance(original, moves.MemberMoveClaim), original
        _ = moves.queue_member_move(member, pending)
        current = moves.admit_member_move(member, request, request.revision, previous=original)
        assert isinstance(current, moves.MemberMoveClaim), current
        self.assertGreater(current.generation, original.generation)
        before = moves.read_member_move_claims(member)

        with self.assertRaisesRegex(ValueError, "deferred profile switch claim changed"):
            moves.replace_admitted_member_move_request(member, original, deferred)
        self.assertEqual(moves.read_member_move_claims(member), before)

        moves.replace_admitted_member_move_request(member, current, deferred)
        self.assertEqual(moves.read_member_move_claims(member), replace(before, admitted=replace(current, request=deferred)))

    def test_test_route_edit_supersedes_pending_and_recovery_keeps_one_admitted_account(self) -> None:
        member = staff.StaffId(fixture_runtime_id("i1716-gomez-4-claim-director"))
        with patch.object(role_map, "is_role_map_host", return_value=True):
            set_test_account("claude2")
            first_revision = moves.member_move_revision("units", member=member, test_member=True)
            superseded = moves.MemberMoveRequest("first", first_revision, "claude2")
            replacement = replace(superseded, operation="replacement")
            _ = moves.queue_member_move(member, superseded)
            _ = moves.queue_member_move(member, replacement)

            def admit(request: moves.MemberMoveRequest) -> moves.MemberMoveClaim | moves.NoAdmittedMemberMove:
                return moves.admit_member_move(member, request, request.revision,
                                               admission=moves.AccountSelectionAdmission("units", test_member=True))

            set_test_account("claude4")
            with ThreadPoolExecutor(2) as pool:
                stalled = tuple(pool.map(admit, (superseded, replacement)))
            self.assertEqual(stalled, (moves.NoAdmittedMemberMove.NONE, moves.NoAdmittedMemberMove.NONE))
            fresh_revision = moves.member_move_revision("units", member=member, test_member=True)
            superseded = replace(superseded, revision=fresh_revision, account="claude4")
            replacement = replace(replacement, revision=fresh_revision, account="claude4")
            _ = moves.queue_member_move(member, superseded)
            _ = moves.queue_member_move(member, replacement)

            with ThreadPoolExecutor(2) as pool:
                results = tuple(pool.map(admit, (superseded, replacement)))
            self.assertIs(results[0], moves.NoAdmittedMemberMove.NONE)
            admitted = results[1]
            assert isinstance(admitted, moves.MemberMoveClaim)

            set_test_account("claude3")
            next_revision = moves.member_move_revision("units", member=member, test_member=True)
            pending = moves.MemberMoveRequest("later", next_revision, "claude3")
            _ = moves.queue_member_move(member, pending)
            self.assertIs(moves.admit_member_move(member, pending, next_revision), moves.NoAdmittedMemberMove.NONE)
            saved = moves.read_member_move_claims(member)
            self.assertEqual(saved.admitted, admitted)
            self.assertEqual(saved.pending, pending)

            recovered = moves.admit_member_move(member, admitted.request, next_revision, previous=admitted)
            assert isinstance(recovered, moves.MemberMoveClaim)
            self.assertEqual(recovered.request, replacement)
            self.assertFalse(moves.finish_member_move(member, admitted))
            self.assertTrue(moves.finish_member_move(member, recovered))
            self.assertIs(moves.admit_member_move(member, pending, first_revision), moves.NoAdmittedMemberMove.NONE)
            next_claim = moves.admit_member_move(member, pending, next_revision)
            assert isinstance(next_claim, moves.MemberMoveClaim)
            self.assertEqual(next_claim.request.account, "claude3")

    def test_test_pins_use_only_their_family_test_route(self) -> None:
        member = staff.StaffId(fixture_runtime_id("i1716-gomez-4-pin-director"))
        with patch.object(role_map, "is_role_map_host", return_value=True):
            path = checked_groups_file(role_map.groups_file())
            path.parent.mkdir(parents=True, exist_ok=True)
            legacy = {"group": "units", "selection": "claude1", "label": "claude2"}
            write_text_atomic(path, json.dumps({"units": "claude1", "member_pins": {member: legacy}}))
            previous = path.read_text()
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "missing claude test account"):
                _ = moves.member_pin(member, "units", test_member=True)
            with moves.use_move_launch_account(member, "units", "claude2"):
                with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "missing claude test account"):
                    _ = moves.member_pin(member, "units", test_member=True)
                self.assertEqual(moves.member_pin(member, "units", test_member=False), note_file.NumberedAccountLabel("claude", 2))
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "missing codex test account"):
                _ = moves.pin_member(member, "workers", "codex9", test_member=True)
            self.assertEqual(path.read_text(), previous)

            write_text_atomic(path, json.dumps({"units": "claude1", "member_pins": {member: legacy},
                                                "test": {"claude": "claude9", "codex": "codex9"}}))
            with moves.use_move_launch_account(member, "units", "claude2"):
                self.assertEqual(moves.member_pin(member, "units", test_member=True), note_file.NumberedAccountLabel("claude", 9))
            self.assertTrue(moves.pin_member(member, "units", "claude9", test_member=True))
            self.assertTrue(moves.pin_member(member, "workers", "codex9", test_member=True))
            self.assertEqual(moves.member_pin(member, "units", test_member=True), note_file.NumberedAccountLabel("claude", 9))
            self.assertEqual(moves.member_pin(member, "workers", test_member=True), note_file.NumberedAccountLabel("codex", 9))
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "the claude test account is claude9"):
                _ = moves.pin_member(member, "units", "claude2", test_member=True, action=moves.MemberPinAction.ROLLBACK)
            self.assertIsInstance(moves.member_pin(member, "units", test_member=False), moves.FollowMemberGroup)
            document = cast(dict[str, object], json.loads(path.read_text()))
            self.assertEqual(document["member_pins"], {})

    def test_profile_pin_admits_its_codex_destination_without_changing_the_pool(self) -> None:
        member = staff.StaffId(fixture_runtime_id("i1716-fixture-director"))
        at = datetime.now(timezone.utc).isoformat()
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at))
            path = checked_groups_file(role_map.groups_file())
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, '{"test":{"codex":"codex9"}}')
            self.assertEqual(moves.member_move_revision("workers", member=member, target="codex2", test_member=True), "")
            self.assertTrue(moves.pin_member(member, "workers", "codex9", test_member=True,
                                             action=moves.MemberPinAction.PROFILE))
            revision = moves.member_move_revision("workers", member=member, target="codex9", test_member=True)
            self.assertTrue(revision)
            admission = moves.AccountSelectionAdmission("workers", test_member=True)
            request = moves.MemberMoveRequest("fixture", revision, "codex9")
            self.assertGreater(moves.admit_authority_member_move(member, admission, request, "codex2"), 0)
            self.assertTrue(moves.pin_member(member, "workers", "codex9", test_member=True, expected_revision=revision))
            self.assertEqual(moves.member_pin(member, "workers", test_member=True), note_file.NumberedAccountLabel("codex", 9))
            self.assertEqual(role_map.read_role_map().workers, "codex2")
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture pool changed.", at))
            self.assertEqual(moves.member_move_revision("workers", member=member, target="codex9", test_member=True), revision)

    def test_a_later_group_selection_replaces_a_staged_pin(self) -> None:
        member = self.add_director("director")
        at = datetime.now(timezone.utc).isoformat()
        stage = moves.PausedProfilePin("a" * 32, stage=True)
        with patch.object(role_map, "is_role_map_host", return_value=True):
            cases: tuple[tuple[role_map.Role, str, str, str], ...] = (
                ("units", "claude1", "claude2", "claude3"), ("workers", "codex1", "codex1", "codex2"))
            for group, initial, target, later in cases:
                with self.subTest(group=group):
                    role_map.write_role_map(role_map.RoleMapChange(group, initial, "Initial.", at))
                    self.assertTrue(moves.pin_member(member, group, target, test_member=False, paused_profile=stage))
                    role_map.write_role_map(role_map.RoleMapChange(group, later, "Changed.", at))
                    self.assertTrue(moves.pin_member(member, group, target, test_member=False, paused_profile=stage))
                    self.assertTrue(moves.pin_member(member, group, target, test_member=False,
                                                     paused_profile=replace(stage, stage=False)))
                    self.assertEqual(moves.member_pin(member, group, test_member=False), moves.FollowMemberGroup())

    def test_retirement_removes_only_the_selected_absent_live_pins(self) -> None:
        member = self.add_director("director")
        other = self.add_director("other")
        with patch.object(role_map, "is_role_map_host", return_value=True):
            for identity in (member, other):
                self.assertTrue(moves.pin_member(identity, "units", "claude2", test_member=False))
            self.assertTrue(moves.pin_member(member, "units", "claude3", test_member=False,
                                             paused_profile=moves.PausedProfilePin("b" * 32, stage=True)))
            with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(())):
                moves.remove_retired_test_pins((), live_members=(member,))
            self.assertEqual(moves.member_pin(member, "units", test_member=False), moves.FollowMemberGroup())
            self.assertEqual(moves.member_pin(other, "units", test_member=False), note_file.NumberedAccountLabel("claude", 2))
            lock = role_map.groups_file().with_suffix(".lock")
            lock.unlink()
            with self.subTest(pin="absent"):
                moves.remove_retired_test_pins((), live_members=(member,))
                self.assertFalse(lock.exists())
                self.assertEqual(moves.member_pin(other, "units", test_member=False), note_file.NumberedAccountLabel("claude", 2))

    def test_live_codex_director_keeps_a_hand_move_until_the_workers_account_changes(self) -> None:
        identity = self.add_director("director")
        record = staff.local_snapshot()
        row = record.by_id(identity)
        assert row is not None
        at = datetime.now(timezone.utc).isoformat()
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(stop_resume, "move_sessions", return_value=[stop_results.ClaudeUp(identity, "w1:p1", "codex3")])):
            for pool, prior in (("", moves.FollowMemberGroup()), ("codex2", moves.FollowMemberGroup()),
                                ("codex2", note_file.NumberedAccountLabel("codex", 4))):
                if pool:
                    role_map.write_role_map(role_map.RoleMapChange("workers", pool, "Fixture pool.", at))
                else:
                    self.assertEqual(role_map.read_role_map().workers, "")
                with self.subTest(prior=prior), patch.object(stop_resume, "move_sessions",
                        return_value=[stop_results.SessionNotFound(identity)]):
                    if isinstance(prior, note_file.NumberedAccountLabel):
                        _ = moves.pin_member(identity, "workers", prior.label, test_member=False, action=moves.MemberPinAction.PROFILE)
                    refused = accounts.move_profile_account(row, record, "codex3", "fixture", "codex2")
                    self.assertIsInstance(refused, accounts.SessionMoveRefused)
                    self.assertEqual(moves.member_pin(identity, "workers", test_member=False), prior)
            _ = accounts.move_profile_account(row, record, "codex3", "fixture", "codex2")
            self.assertEqual(moves.member_pin(identity, "workers", test_member=False), note_file.NumberedAccountLabel("codex", 3))
            self.assertTrue(moves.member_move_revision("workers", member=identity, target="codex3", test_member=False))
            self.assertEqual(role_map.read_role_map().workers, "codex2")
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool changed.", at))
            self.assertEqual(moves.member_pin(identity, "workers", test_member=False), moves.FollowMemberGroup())

    def test_stopping_a_batch_keeps_recovery_on_its_original_destination(self) -> None:
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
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
        name = "i1716-gomez-4-stop-move-director"
        identity = self.add_director(name)
        for index, (case, state, receipt, expected) in enumerate(cases, start=1):
            with self.subTest(case=case):
                earlier = moves.native_group_claim(identity, identity)
                batch = f"{index:032x}"
                member = moves.MoveMemberProgress(moves.MoveMember(identity, "director"), state, source_account="claude4")
                progress = moves.MoveProgress(batch, "units", "claude5", "", moves.MoveInitiator.CONSOLE, at, (member,))
                moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"),
                                           name=name)
                if isinstance(earlier, moves.MemberMoveClaim):
                    self.assertEqual(moves.group_admission_target(earlier.request.operation, identity), "claude5")
                    self.assertTrue(moves.finish_member_move(staff.StaffId(identity), earlier))
                if receipt:
                    fence = moves.read_group_admission_fence(batch, identity, identity, "")
                    self.assertIsInstance(moves.admit_group_member(fence, "claude5"), moves.MemberMoveClaim)
                    fence = moves.read_group_admission_fence(batch, identity, identity, "")
                    self.assertIs(moves.admit_group_member(fence, "claude6"), moves.NoAdmittedMemberMove.NONE)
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
                    self.assertEqual(recovery.request_id == batch, receipt)
                    self.assertEqual(recovery.target, "claude5")
                self.assertEqual(finished.progress.members[0].state, expected)
                self.assertEqual((finished.progress.moved_count, finished.progress.not_moved_count), (0, 1))

    def test_stop_recovers_a_saved_group_claim_without_the_staff_row(self) -> None:
        name = "i1716-gomez-4-stop-missing-director"
        identity = self.add_director(name)
        batch = "a" * 32
        at = datetime.now(timezone.utc)
        member = moves.MoveMemberProgress(moves.MoveMember(identity, name), moves.MemberMoving(at, "claude5"),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", "claude5", "", moves.MoveInitiator.CONSOLE, at, (member,))
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"), name=name)
        claim = moves.MemberMoveRequest(batch, "fixture selection", "claude5", moves.NativeGroupMove(identity, identity))
        _ = moves.queue_member_move(identity, claim)
        self.assertIsInstance(moves.admit_member_move(identity, claim, claim.revision), moves.MemberMoveClaim)
        self.assertEqual(moves.group_member_admissions(batch), {})
        moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        _ = self.staff_file.write_text('{"schema": 2, "rows": []}')

        moves.finish_stopped_group_batch(moves.read_tracked_move(batch), moves.GroupStopRequest("claude6", "prior", at))

        recovery = moves.read_latest_request(identity)
        assert isinstance(recovery, moves.LatestMoveRequest)
        self.assertNotEqual(recovery.request_id, batch)
        self.assertEqual((recovery.target, recovery.explicit_group_scope), ("claude5", True))
        self.assertTrue(recovery.generation)
        state = moves.read_tracked_move(batch).progress.members[0].state
        assert isinstance(state, moves.MemberMoveFailed)
        self.assertTrue(state.stopped)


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

    def test_clear_keeps_the_original_move_until_its_retry_ends(self) -> None:
        at = datetime.now(timezone.utc)
        row = moves.MoveMemberProgress(moves.MoveMember(self.identity, "director"),
                                       moves.MemberMoveFailed(at, timedelta(), "busy", "claude3"))
        parent = moves.MoveProgress("a" * 32, "units", "claude3", "", moves.MoveInitiator.AUTOMATIC, at, (row,))
        owner = moves.own_claim_owner()
        moves.finish_move_progress(moves.TrackedMove(parent, owner, at))
        retry = replace(parent, batch_id="b" * 32, retry_of=parent.batch_id, initiator=moves.MoveInitiator.CONSOLE,
                        members=(replace(row, state=moves.MemberMoving(at, "claude3"), waited_for="the check of the session tabs"),))
        moves.write_move_progress(moves.TrackedMove(retry, owner, at))
        self.assertEqual(moves.read_tracked_move(retry.batch_id).progress, retry)
        with patch.object(moves, "group_batch_live", return_value=True):
            self.assertEqual(moves.clear_moves(None), 0)
            with self.assertRaisesRegex(moves.ActiveMoveNotCleared, "A retry is running"):
                _ = moves.clear_moves(parent.batch_id)
        done = replace(retry, members=(replace(row, state=moves.MemberMoved(at, timedelta(), target="claude3")),))
        moves.finish_move_progress(moves.TrackedMove(done, owner, at))
        self.assertEqual(moves.clear_moves(parent.batch_id), 1)
        self.assertEqual(moves.read_move_progress(), ())

    def failed_moves(self, at: datetime, *states: moves.MoveMemberState) -> list[moves.TrackedMove]:
        """Save one ended move for each state of the worker. A second worker failed in each of them."""
        records: list[moves.TrackedMove] = []
        for index, state in enumerate(states):
            rows = tuple(moves.MoveMemberProgress(moves.MoveMember(reference, "fixture"), found, moves.MoveMemberKind.STAFF)
                         for reference, found in (("worker", state), ("other", moves.MemberMoveFailed(at, timedelta(), "busy", "claude3"))))
            record = moves.TrackedMove(moves.MoveProgress(f"{index:032x}", "workers", "claude3", "", moves.MoveInitiator.HAND, at, rows),
                                       moves.own_claim_owner(), at, ended=at)
            moves.write_move_progress(record)
            records.append(record)
        return records

    def test_a_good_move_settles_only_the_older_failed_rows_of_its_worker(self) -> None:
        at = datetime.now(timezone.utc)
        second, failed = timedelta(seconds=1), moves.MemberMoveFailed(at, timedelta(seconds=2), "busy", "claude3", stopped=True)
        settled = moves.MemberMoved(at, timedelta(seconds=2), target="claude2", later=True, kept_stopped=True)
        cases: tuple[tuple[moves.MoveMemberState, moves.MoveMemberState], ...] = (
            (failed, settled),
            (moves.MemberRetainedOnAccount(at, timedelta(seconds=2), "busy", "claude4", account="claude1"), settled),
            *((state, state) for state in (
                replace(failed, ended=at + timedelta(hours=1)), moves.MemberMoved(at, second, target="claude3"),
                moves.MemberAlreadyOnTarget(at, second, "claude3"))))
        records = self.failed_moves(at, *(state for state, _ in cases))
        # The good move also ends the open message of the failed move.
        row, other = records[0].progress.members
        moves.write_move_progress(replace(records[0], progress=replace(records[0].progress, members=(
            replace(row, resume_message=moves.MoveResumeMessage.UNCONFIRMED, resume_command="send",
                    late_resume=moves.LateResume("session", "move", "Continue.")), other))))
        folder = moves.store_file().parent / "move-progress"
        _ = (folder / f"{'e' * 32}.json").write_text("{")
        moves.settle_failed_rows("worker", "claude2")
        for record, (_, state) in zip(records, cases, strict=True):
            row, other = record.progress.members
            self.assertEqual(moves.read_tracked_move(record.progress.batch_id),
                             replace(record, progress=replace(record.progress, members=(replace(row, state=state), other))))
        self.assertEqual((folder / f"{'e' * 32}.json").read_text(), "{")

    def test_a_good_move_settles_an_unfinished_row_only_after_its_writer_ended(self) -> None:
        at = datetime(2026, 12, 25, tzinfo=timezone.utc)
        ended, = self.failed_moves(at, moves.MemberMoving(at, "claude3"))
        opened = replace(ended, updated=at + timedelta(seconds=3), ended=moves.MoveNotEnded())
        moves.write_move_progress(opened)
        moves.settle_failed_rows("worker", "claude2")
        self.assertEqual(moves.read_tracked_move(opened.progress.batch_id), opened)
        with patch.object(moves, "group_batch_live", return_value=False):
            moves.settle_failed_rows("worker", "claude2")
        row, other = opened.progress.members
        moved = moves.MemberMoved(opened.updated, timedelta(seconds=3), target="claude2", later=True,
                                  kept_stopped=True)
        self.assertEqual(moves.read_tracked_move(opened.progress.batch_id),
                         replace(opened, progress=replace(opened.progress, members=(replace(row, state=moved), other))))

    def test_a_writer_keeps_the_settled_row_but_not_the_row_that_it_moves_again(self) -> None:
        at = datetime(2026, 12, 25, tzinfo=timezone.utc)
        record, = self.failed_moves(at, moves.MemberMoveFailed(at, timedelta(), "busy", "claude3"))
        moves.settle_failed_rows("worker", "claude2")
        saved = moves.read_tracked_move(record.progress.batch_id)
        self.assertIsInstance(saved.progress.members[0].state, moves.MemberMoved)
        moves.write_move_progress(record)
        self.assertEqual(moves.read_tracked_move(record.progress.batch_id), saved)
        row, other = record.progress.members
        for state in (moves.MoveQueued(), moves.MemberMoveFailed(at + timedelta(seconds=2), timedelta(), "busy", "claude3")):
            moves.write_move_progress(saved)
            again = replace(record, progress=replace(record.progress, members=(replace(row, state=state), other)))
            moves.write_move_progress(again)
            self.assertEqual(moves.read_tracked_move(record.progress.batch_id), again)

    def test_a_good_move_keeps_a_cleared_record_absent_and_ignores_a_failed_write(self) -> None:
        with redirect_stderr(io.StringIO()) as errors:
            moves.settle_failed_rows("worker", "claude2")
        self.assertEqual(errors.getvalue(), "")
        at = datetime.now(timezone.utc)
        record, = self.failed_moves(at, moves.MemberMoveFailed(at, timedelta(), "busy", "claude3"))
        for error in (OSError, RecursionError):
            with (self.subTest(error=error), patch.object(moves, "_write_move_progress", side_effect=error),
                  redirect_stderr(io.StringIO()) as errors):
                moves.settle_failed_rows("worker", "claude2")
            self.assertEqual(errors.getvalue(), f"moves: worker: could not settle a failed move ({error.__name__})\n")
        self.assertEqual(moves.read_tracked_move(record.progress.batch_id), record)
        self.assertEqual(moves.clear_moves(None), 1)
        moves.settle_failed_rows("worker", "claude2")
        self.assertEqual(moves.read_move_progress(), ())

    def test_a_damaged_record_stops_only_a_write_that_needs_its_message(self) -> None:
        at = datetime.now(timezone.utc)
        record, = self.failed_moves(at, moves.MemberMoveFailed(at, timedelta(), "busy", "claude3"))
        path = moves.store_file().parent / "move-progress" / f"{record.progress.batch_id}.json"
        _ = path.write_text("{")
        row, other = record.progress.members
        waiting = replace(row, resume_message=moves.MoveResumeMessage.UNCONFIRMED, resume_command="send")
        with self.assertRaises(ValueError):
            moves.write_move_progress(replace(record, progress=replace(record.progress, members=(waiting, other))))
        moves.write_move_progress(record)
        self.assertEqual(moves.read_tracked_move(record.progress.batch_id), record)

    def test_move_record_reads_step_times_and_legacy_records(self) -> None:
        batch = "b" * 32
        at = datetime(2026, 12, 12, tzinfo=timezone.utc)
        row = moves.MoveMemberProgress(moves.MoveMember(self.identity, "director"), moves.MoveQueued())
        progress = moves.MoveProgress(batch, "units", "claude3", "", moves.MoveInitiator.HAND, at, (row,))
        legacy = moves.TrackedMove(progress, moves.ClaimOwner(123, "fixture"), at)
        fixture = {
            "group": "units", "target": "claude3", "initiator": moves.MoveInitiator.HAND.value,
            "started": at.isoformat(), "updated": at.isoformat(), "ended": None,
            "pid": 123, "start": "fixture",
            "members": [{"reference": self.identity, "name": "director", "state": "queued"}],
        }
        path = moves.store_file().parent / "move-progress" / f"{batch}.json"
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps(fixture), encoding="utf-8")
        self.assertEqual(moves.read_tracked_move(batch), legacy)

        batch_times = {moves.MoveStep.TRIGGER_TO_ADMISSION: 0.75, moves.MoveStep.MEMBER_DISCOVERY: 0.25,
                       moves.MoveStep.OWNER_LOOKUP: 0.125}
        member_times = {moves.MoveStep.ROW_LOCK: 0.015625, moves.MoveStep.CLAIM: 0.03125,
                        moves.MoveStep.SOURCE_READ: 0.0625, moves.MoveStep.FIRST_SIGNAL: 0.5,
                        moves.MoveStep.CONFIRMED_EXIT: 0.0}
        timing = moves.member_step_times.set(member_times)
        try:
            with patch("time.monotonic", side_effect=[1.0, 1.25, 2.0, 2.5]):
                for _ in range(2):
                    with moves.time_step(moves.MoveStep.REGISTRY_READ):
                        pass
        finally:
            moves.member_step_times.reset(timing)
        member_times.update({moves.MoveStep.EXIT_TO_SUBMIT: 3.25, moves.MoveStep.RESUME_SETUP: 0.25,
                             moves.MoveStep.PANE_OPEN: 1.0, moves.MoveStep.COMMAND_BUILD: 0.75,
                             moves.MoveStep.EXIT_TO_SUBMIT_GAP: 0.5})
        timed = replace(legacy, progress=replace(progress, step_times=batch_times,
                        members=(replace(row, step_times=member_times),)))
        moves.write_move_progress(timed)
        data = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(data["step_times"], {"trigger_to_admission": 0.75, "member_discovery": 0.25,
                                            "owner_lookup": 0.125})
        member_data, = cast(list[dict[str, object]], data["members"])
        self.assertEqual(member_data["step_times"], {"row_lock": 0.015625, "claim": 0.03125,
            "source_read": 0.0625, "first_signal": 0.5, "confirmed_exit": 0.0,
            "registry_read": 0.75, "exit_to_submit": 3.25, "resume_setup": 0.25,
            "pane_open": 1.0, "command_build": 0.75, "exit_to_submit_gap": 0.5})
        self.assertEqual(moves.read_tracked_move(batch), timed)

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

    def test_claim_owner_transfer_retains_only_the_saved_generation(self) -> None:
        for name in ("i1716-live-director", "test-director"):
            with self.subTest(name=name):
                request = moves.LatestMoveRequest("a" * 32, "claude3", False, moves.ClaimOwner(123, "parent"))
                moves.write_latest_request(self.identity, request, name=name)
                saved = moves.read_latest_request(self.identity)
                assert isinstance(saved, moves.LatestMoveRequest)
                self.assertTrue(saved.generation)
                child = moves.ClaimOwner(456, "child")
                self.assertTrue(moves.set_claim_owner(self.identity, request.request_id, child))
                transferred = moves.read_latest_request(self.identity)
                assert isinstance(transferred, moves.LatestMoveRequest)
                self.assertEqual(transferred.owner, child)
                self.assertTrue(transferred.generation)
                self.assertNotEqual(transferred.generation, saved.generation)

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

    def test_live_process_cannot_prove_a_missing_turn(self) -> None:
        now = datetime.now(timezone.utc)
        failure = moves.MemberMoveFailed(now, timedelta(), "No turn.", "claude6", turn_pending=True)
        member = moves.MoveMemberProgress(moves.MoveMember(self.identity, "alpha"), failure, moves.MoveMemberKind.NATIVE)
        progress = moves.MoveProgress("b" * 32, "sessions", "claude6", "", moves.MoveInitiator.HAND, now, (member,))
        moves.finish_move_progress(moves.TrackedMove(progress, moves.ClaimOwner(21, "move process"), now))

        def live_targets(wanted: set[moves.ClaudeMoveTarget]) -> set[moves.ClaudeMoveTarget]:
            return wanted

        with patch.object(moves, "_live_claude_targets", side_effect=live_targets):
            visible, = moves.read_move_progress()
        self.assertEqual(visible.members[0].state, failure)
        self.assertEqual(visible.moved_count, 0)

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
                    checks = moves.recorded_move_retry_observations((visible,))
                    self.assertEqual({key for key, found in checks.items() if isinstance(found.check, moves.MoveRetryAllowed)},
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

    def test_group_restore_finishes_with_invalid_previous_selection_metadata(self) -> None:
        requested = datetime(2026, 11, 22, tzinfo=timezone.utc)
        previous = moves.PreviousExplicitSelection("claude1", "claude1")
        restore = moves.PendingGroupRestore("selection-1", previous, "before")
        path = moves.store_file().parent / "move-progress" / "stops" / "units.json"
        for kind in ("missing", "invalid"):
            with self.subTest(kind=kind):
                moves.request_group_stop("units", set(), {restore.selection}, restore=restore, now=requested)
                document = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                fields = cast(dict[str, object], document["restore"])
                if kind == "missing":
                    del fields["previous"]
                else:
                    fields["previous"] = "invalid account"
                _ = path.write_text(json.dumps(document), encoding="utf-8")

                moves.finish_group_restore("units", "after", "claude1")

                saved = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                self.assertEqual(cast(dict[str, object], saved["restore"])["state"], "restored")
                self.assertEqual(saved["paused_revision"], "after")
                self.assertEqual(moves.group_stop_request("units", "", restore.selection),
                                 moves.GroupStopRequest("", "after", requested, "claude1"))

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
        with moves.store_file().open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps(dict(kind="routed to claude", at=self.common()["at"],
                tool="codex", fallback_at=self.common()["at"], owner="codex1", cause="auto",
                why="auto: workers-claude", moved=["direct"])) + "\n")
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

    def test_move_append_writes_one_complete_encoded_line(self) -> None:
        with patch.object(os, "write", wraps=os.write) as write:
            moves.append_move(self.requested())
        write.assert_called_once()
        line = cast(bytes, write.call_args.args[1])
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line)["move_id"], "transition-1")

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
        _ = self.enterContext(scratch_account_home(
            home, {"XDG_STATE_HOME": str(home / "state"), "CODEX_HOME": str(home / ".codex")}, clear=False))
        Path(os.environ["NOTIFIER_SESSIONS_DIR"]).mkdir(parents=True, exist_ok=True)
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf")
        set_test_account("claude1")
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
        _ = self.enterContext(patch.object(worker_panes, "observe_parents", side_effect=self.stopped_parents))

    def stopped_parents(self, parents: Sequence[staff.StaffRow], record: staff.StaffSnapshot
                        ) -> dict[staff.StaffId, list[worker_panes.WorkerPane]]:
        return {parent.id: self.stopped_workers(parent.id, record) for parent in parents}

    @staticmethod
    def stopped_workers(parent: staff.StaffId, record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
        return [worker_panes.StoppedWorker(row, "fixture-pane", "fixture-terminal")
                for row in record.find(kind="worker", parent=parent)]

    def stop_worker(self, move: pane_moves.WorkerMove,
                    hold: worker_panes.WorkerLockHold, claim_renewals: ExitStack, *,
                    prepared: object = moves.NoAdmittedMemberMove.NONE
                    ) -> accounts.SessionMoveOutcome | pane_moves.WorkerMoveNeedsAdmission:
        del hold, claim_renewals
        if move.row.id == self.failed_worker and prepared is moves.NoAdmittedMemberMove.NONE:
            return pane_moves.WorkerMoveNeedsAdmission(move, "claude2")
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
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf")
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
                    preview = f"would close its idle pane; the next assign starts it on {target}"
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
                name = "first-fails-" + failure
                failed, failed_run = self.worker(name, "claude")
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
                expected = {"stop": "source process could not stop", "locked": "dispatch lock is held",
                            "malformed-claim": "Extra data"}
                self.assertIn(expected[failure], failed_line)
                self.assertIn("pending", healthy_line)
                self.assertIn("claude1", healthy_line)
                _ = staff.retire(failed.id)
                _ = staff.retire(healthy.id)


@dataclass
class MoveFileTrace:
    staff_reads: list[tuple[str, str]] = field(default_factory=list)
    requests: list[dict[str, object]] = field(default_factory=list)
    group_writes: list[dict[str, object]] = field(default_factory=list)


@contextmanager
def record_move_files() -> Generator[MoveFileTrace]:
    trace = MoveFileTrace()
    initial_snapshot = staff.initial_snapshot
    local_snapshot = staff.local_snapshot
    def initial() -> staff.StaffSnapshot:
        trace.staff_reads.append(("initial", stack(context=0)[1].function))
        return initial_snapshot()

    def local() -> staff.StaffSnapshot:
        trace.staff_reads.append(("local", stack(context=0)[1].function))
        return local_snapshot()

    def write(path: Path, content: str, *, new_file_mode: int | None = None,
              before_replace: Callable[[], None] | None = None) -> None:
        if path.name == "groups.json":
            _ = checked_groups_file(path)
        write_text_atomic(path, content, new_file_mode=new_file_mode, before_replace=before_replace)
        if path.parent.name == "latest-requests":
            trace.requests.append(cast(dict[str, object], json.loads(content)))
        elif path.name == "groups.json":
            trace.group_writes.append(cast(dict[str, object], json.loads(content)))

    with (patch.object(staff, "initial_snapshot", new=initial), patch.object(staff, "local_snapshot", new=local),
          patch.object(moves, "write_text_atomic", new=write)):
        yield trace


class WorkerGroupAdmissionTests(unittest.TestCase):
    @staticmethod
    def continuation_transcript(fixture: test_accounts.PaneWorkerMoveTests, worker: staff.StaffRow, target: str) -> Path:
        if target.startswith("codex"):
            return fixture.root / f".{target}" / "sessions" / f"rollout-{worker.current_session}.jsonl"
        return Path.home() / f".{target}" / "projects" / "fixture" / f"{worker.current_session}.jsonl"

    @staticmethod
    def save_continuation(path: Path, target: str, prompt: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = ({"type": "event_msg", "payload": {"type": "user_message", "message": prompt}}
                 if target.startswith("codex") else {"type": "user", "message": {"role": "user", "content": prompt}})
        with path.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps(entry) + "\n")

    @staticmethod
    def record_pane_receipts(fixture: test_accounts.PaneWorkerMoveTests, worker: staff.StaffRow, target: str) -> None:
        from scripts.herdr.test_worker_panes import PaneWorld

        world = cast(object, fixture.world)
        assert isinstance(world, PaneWorld)
        world_run = world.run
        transcript = WorkerGroupAdmissionTests.continuation_transcript(fixture, worker, target)

        def record_prompt(*arguments: str, deadline: float = math.inf) -> str:
            result = world_run(*arguments, deadline=deadline)
            if arguments[:2] == ("agent", "prompt") and "Account move ID:" in arguments[3]:
                WorkerGroupAdmissionTests.save_continuation(transcript, target, arguments[3])
            return result

        _ = fixture.enterContext(patch.object(world, "run", side_effect=record_prompt))

    def use_pane_peer(self, fixture: test_accounts.PaneWorkerMoveTests) -> Callable[[tuple[str, ...]], str]:
        authority_store = moves.store_file()
        peer_store = fixture.root / "peer-state" / "moves.jsonl"
        _ = fixture.enterContext(patch.object(moves, "store_file", return_value=peer_store))

        def serve(arguments: tuple[str, ...]) -> str:
            output = io.StringIO()
            with (patch.object(moves, "store_file", return_value=authority_store),
                  patch.object(role_map, "is_role_map_host", return_value=True),
                  redirect_stdout(output), redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(accounts.main(list(arguments)), 0, errors.getvalue())
            return output.getvalue()

        return serve

    def check_console_workers_move(self, target: str) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = home / "workers-move.log"
        with (scratch_account_home(home, {"XDG_STATE_HOME": str(home / "state")}),
              patch.object(quota_alert, "move_workers_now", autospec=True) as move_now):
            code = quota_alert.main(["console-group-move", "--log", str(log), "--requester", "", "workers", target])

        self.assertEqual(code, 0, log.read_text(encoding="utf-8"))
        move_now.assert_called_once_with(target, initiator="nate: console page")

    def test_console_workers_move_dispatches_a_claude_target(self) -> None:
        self.check_console_workers_move("claude2")

    def test_console_workers_move_dispatches_a_codex_target(self) -> None:
        self.check_console_workers_move("codex2")

    def test_status_selects_the_account_on_the_active_workers_route(self) -> None:
        from scripts.accounts.test_accounts import AccountsTests

        fixture = set_up_fixture(self.addCleanup, AccountsTests())
        _ = (Path(os.environ["CONF_DIR"]) / "statusline.conf").write_text("", encoding="utf-8")
        fixture.login_directory("claude2", "claude@example.invalid", default=True)
        fixture.write_note("codex1", "codex@example.invalid")
        fixture.codex_login("codex@example.invalid", fixture.home / ".codex1")
        at = datetime.now(timezone.utc)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture selection.", at.isoformat()))

        def selected_workers() -> list[str]:
            reading = accounts.read_status(source=accounts.StoredUsageOnly())
            return [row.label for row in reading.rows if "workers" in row.selected_roles]

        self.assertEqual(selected_workers(), ["codex1"])
        role_map.write_role_map(role_map.WorkersClaudeRouteChange(
            role_map.NamedWorkersClaudeAccount("claude2", at + timedelta(days=1)),
            "Fixture selection.", at.isoformat()))
        self.assertEqual(selected_workers(), ["claude2"])

        role_map.write_role_map(role_map.WorkersClaudeRouteChange(
            role_map.NamedWorkersClaudeAccount("claude9", at + timedelta(days=1)),
            "Fixture selection.", at.isoformat()))
        reading = accounts.read_status(source=accounts.StoredUsageOnly())
        self.assertNotIn("claude9", [row.label for row in reading.rows])
        self.assertEqual([line["group"] for line in accounts.status_board(reading)["rows"]
                          if "group" in line and line["group"]["group"] == "workers"],
                         [{"account": "codex1", "group": "workers"}])

    def test_live_worker_uses_the_base_pin_on_an_old_authority(self) -> None:
        self.exercise_old_authority_worker("implementer", development=False)

    def test_test_worker_move_refuses_on_an_old_authority(self) -> None:
        self.exercise_old_authority_worker("i1716-gomez-4-old-authority-worker", development=True)

    def exercise_old_authority_worker(self, name: str, *, development: bool) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=development, replay_test_move=development))
        worker = fixture.worker(name)
        fixture.dispatch(worker)
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        requests: list[tuple[str, ...]] = []
        base_pin_write = ("member-pin-write", worker.id, "showrunners", "claude2")
        base_pin_read = ("member-pin-read", worker.id, "showrunners")

        def old_authority(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            requests.append(arguments)
            output = io.StringIO()
            with old_pin_authority(arguments), patch.object(role_map, "is_role_map_host", return_value=True), redirect_stdout(output):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return output.getvalue()

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=old_authority), record_move_files() as trace):
            result = fixture.move("claude2")
        # Check the group requests separately from the individual worker protocol.
        route, clear, *requests = requests
        self.assertEqual(route[0], "role-map-write")
        self.assertEqual(role_map.read_role_map().workers_claude, role_map.claude_workers_route("claude2"))
        self.assertEqual(clear, ("member-pin-write", "clear-claude-workers"))
        if development:
            self.assertIn("missing claude test account", result.stderr)
            self.assertEqual(set(requests), {("role-map-read",)})
            self.assertEqual(trace.group_writes, [])
            fixture.stop.assert_not_called()
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([request for request in requests if request[0].startswith("member-")],
                         [(*base_pin_read, "test-role", "revision", "claude2"), base_pin_write])
        self.assertEqual([Path(request[2]["CLAUDE_CONFIG_DIR"]).name for request in fixture.world.requests], [".claude2"])
        continuation, = [command for command in fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertIn("moved from claude1 to claude2", continuation[-1])
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        if not development:
            document, = trace.group_writes
            pin = {"group": "showrunners", "selection": document["showrunners"], "label": "claude2"}
            self.assertEqual(document["member_pins"], {worker.id: pin})
            self.assertEqual(trace.requests, [])
            self.assertEqual(trace.staff_reads, [
                ("local", "_run_worker_moves"), ("local", "_observe"), ("local", "worker_dispatch_state"),
                ("local", "worker_pass"), ("local", "_observe"), ("local", "worker_dispatch_state"),
                ("local", "worker_pass"), ("local", "_observe"), ("local", "worker_pass"),
                ("local", "worker_dispatch_state"), ("initial", "row_operation"), ("local", "configured_launch"),
                ("local", "read_valid_entries"), ("initial", "agent_kind"), ("initial", "_record_home"),
                ("initial", "write"), ("local", "worker_pass"), ("local", "_run_worker_moves"),
            ])

    def test_worker_group_recovers_the_admitted_move(self) -> None:

        boundaries = ((moves, "queue_member_move"), (moves, "admit_member_move"), (moves, "pin_member"),
                      (moves, "pin-error"), (moves, "pin-refused"),
                      (restart, "stop_row"), (worker_panes, "start_or_resume"), (pane_moves, "_continue_pass"),
                      (herdr, "prompt"), (herdr, "prompt-error"), (herdr, "prompt-exit"), (herdr, "prompt-exit-twice"),
                      (moves, "finish_member_move"))
        for module, boundary in boundaries:
            with self.subTest(boundary=boundary), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
                self.exercise_worker_restart(fixture, module, boundary)

    def test_worker_move_renews_its_claim_and_stops_renewing_on_exit(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
        set_test_account("claude2")
        worker = fixture.worker("i1716-gomez-4-claim-lease")
        fixture.dispatch(worker)
        _ = write_config_fixture(fixture.root / "conf/accounts.conf", "move.admitted_claim_lease_seconds=30\n")

        renewal: list[Callable[[], None]] = []
        intervals: list[float] = []
        stamps: list[float] = []
        errors = io.StringIO()
        end = threading.Event()
        stamp = 1_700_000_000
        now = float(stamp)
        utime = os.utime

        def start_thread(*, target: Callable[[], None], daemon: bool) -> Mock:
            self.assertTrue(daemon)
            return Mock(start=lambda: renewal.append(target))

        def wait(interval: float) -> bool:
            nonlocal now
            if end.is_set() or len(intervals) == 2:
                return True
            intervals.append(interval)
            now += interval
            return False

        def touch(path: Path, times: tuple[float, float]) -> None:
            if len(intervals) == 1:
                raise RuntimeError("Fixture renewal failed once.")
            utime(path, times)

        def exit_during_stop(*_args: object, **_kwargs: object) -> None:
            claim_file, = moves.member_move_claim_folder().glob("native-*")
            utime(claim_file, (stamp, stamp))
            renew, = renewal
            with (patch.object(time, "time", side_effect=lambda: now), patch.object(os, "utime", new=touch),
                  redirect_stderr(errors)):
                renew()
            stamps.append(claim_file.stat().st_mtime)
            raise SystemExit("Fixture exit during the stop.")

        with (patch.object(moves, "Thread", side_effect=start_thread, create=True),
              patch.object(moves, "Event", return_value=end, create=True),
              patch.object(end, "wait", side_effect=wait),
              patch.object(fixture.stop, "side_effect", exit_during_stop),
              self.assertRaisesRegex(SystemExit, "Fixture exit during the stop")):
            _ = fixture.move("claude2")

        self.assertEqual(intervals, [10, 10])
        self.assertEqual(stamps, [stamp + 20])
        self.assertTrue(end.is_set())
        self.assertIn("could not refresh the admitted move claim: Fixture renewal failed once.", errors.getvalue())

    def test_account_moves_race_a_new_workers_selection(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
        set_test_account("codex2")
        worker = fixture.worker("i1716-gomez-4-racing-worker", family="codex")
        fixture.dispatch(worker)
        self.record_pane_receipts(fixture, worker, "codex3")
        serve = self.use_pane_peer(fixture)
        requests: list[tuple[str, ...]] = []
        overlap: list[accounts.GroupMoveStarted | accounts.GroupMoveStartFailed] = []
        pending: list[moves.MemberMoveRequest] = []

        def authority(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            requests.append(arguments)
            if arguments[:4] == ("member-pin-write", worker.id, "workers", "codex2") and not overlap:
                original = moves.read_member_move_claims(worker.id)
                assert isinstance(original.pending, moves.MemberMoveRequest)
                pending.append(original.pending)
                self.assertIs(original.admitted, moves.NoAdmittedMemberMove.NONE)
                fixture.stop.assert_not_called()
                set_test_account("codex3")
                concurrent = accounts.move_workers("codex3", follow_role=True)
                assert isinstance(concurrent, (accounts.GroupMoveStarted, accounts.GroupMoveStartFailed)), concurrent
                overlap.append(concurrent)
            return serve(arguments)

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=authority),
              patch.object(accounts, "_current_workers_target", side_effect=lambda: moves.test_member_account("workers").label)):
            result = accounts.move_workers("codex2", follow_role=True)
        assert isinstance(result, (accounts.GroupMoveStarted, accounts.GroupMoveStartFailed)), result
        self.assertEqual(result.returncode, 0, result.stderr)
        concurrent, = overlap
        self.assertEqual(concurrent.returncode, 0, concurrent.stderr)
        stale, = pending
        self.assertEqual(stale.account, "codex2")
        self.assertIn(("member-pin-read", worker.id, "workers", "test-role", "revision", "codex2"), requests)
        self.assertEqual([Path(request[2]["CODEX_HOME"]).name for request in fixture.world.requests], [".codex3"])
        fixture.stop.assert_called_once()
        entries = [entry for entry in moves.read_moves() if entry["subject"] == worker.id]
        requested, confirmed = entries
        self.assertEqual((requested["kind"], requested.get("to"), confirmed["kind"]),
                         ("requested", "codex3", "confirmed"))
        self.assertEqual(requested["move_id"], confirmed["move_id"])
        self.assertNotEqual(requested["move_id"], stale.operation)
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_remote_worker_pin_checks_release_the_run_and_worker_locks(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
        set_test_account("claude2")
        worker = fixture.worker("i1716-gomez-4-remote-worker")
        fixture.dispatch(worker)
        self.record_pane_receipts(fixture, worker, "claude2")
        serve = self.use_pane_peer(fixture)
        name = staff.WorkerName.parse(worker.name)
        checks: list[tuple[str, ...]] = []

        def check(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            command = arguments[0]
            if command.startswith("member-"):
                checks.append(arguments)
                with accounts.hold_workers_move_for_stop() as run:
                    if arguments == ("member-pin-write", "clear-claude-workers"):
                        self.assertIs(run, file_lock.LockResult.BUSY)
                    else:
                        self.assertIs(run, file_lock.LockResult.ACQUIRED)
                with worker_panes.worker_lock(fixture.owner.id, name) as hold:
                    self.assertIsInstance(hold, worker_panes.WorkerLockHold)
            return serve(arguments)

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=check)):
            result = fixture.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(("member-pin-read", worker.id, "showrunners", "test-role", "revision", "claude2"), checks)
        self.assertIn(("member-pin-write", worker.id), [arguments[:2] for arguments in checks])
        self.assertEqual(len(fixture.world.launches), 1)

    def test_peer_finishes_the_authority_generation_after_a_lost_finish_call(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
        set_test_account("claude2")
        worker = fixture.worker("i1716-gomez-2-peer-finish")
        fixture.dispatch(worker)
        self.record_pane_receipts(fixture, worker, "claude2")
        authority_store = moves.store_file()
        prior = moves.MemberMoveRequest("a" * 32, "earlier-selection", "claude1")
        _ = moves.queue_member_move(worker.id, prior)
        completed = moves.admit_member_move(worker.id, prior, prior.revision)
        assert isinstance(completed, moves.MemberMoveClaim)
        self.assertTrue(moves.finish_member_move(worker.id, completed))
        serve = self.use_pane_peer(fixture)
        finishes: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[:2] == ("member-move-claim", "finish"):
                finishes.append(arguments)
                with accounts.hold_workers_move_for_stop() as run:
                    self.assertIs(run, file_lock.LockResult.ACQUIRED)
                with worker_panes.worker_lock(fixture.owner.id, staff.WorkerName.parse(worker.name)) as worker_lock:
                    self.assertIsInstance(worker_lock, worker_panes.WorkerLockHold)
                if len(finishes) == 1:
                    raise OSError("Fixture lost the authority finish call.")
            return serve(arguments)

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send)):
            pending = fixture.move("claude2")
            self.assertIsInstance(pending, accounts.GroupMoveStartFailed, pending)
            self.assertIn("move completion unconfirmed", pending.stderr)
            local = moves.read_member_move_claims(worker.id).admitted
            assert isinstance(local, moves.MemberMoveClaim)
            with patch.object(moves, "store_file", return_value=authority_store):
                host_claim = moves.read_member_move_claims(worker.id).admitted
            assert isinstance(host_claim, moves.MemberMoveClaim)
            self.assertEqual(host_claim.request.operation, local.request.operation)
            self.assertGreater(host_claim.generation, local.generation)
            recovered = fixture.move("claude2")

        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        finish = ("member-move-claim", "finish", worker.id, local.request.operation, str(host_claim.generation))
        self.assertEqual(finishes, [finish, finish])
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        with patch.object(moves, "store_file", return_value=authority_store):
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertEqual(len(fixture.world.launches), 1)
        self.assertEqual(len([command for command in fixture.world.commands if command[:2] == ("agent", "prompt")]), 1)

    def test_a_page_save_of_an_idle_worker_takes_no_claim_at_the_authority(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        worker = fixture.worker(live=False)
        fixture.dispatch(worker, status="completed")
        _ = fixture.world.locations.pop("w1:p1")
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        authority_store = moves.store_file()
        serve = self.use_pane_peer(fixture)

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            self.assertNotEqual(arguments[:1], ("member-move-claim",))
            return serve(arguments)

        def save(operation: str) -> accounts.SessionMoveOutcome:
            return pane_moves.move_worker(worker, staff.local_snapshot(), "claude2", "account move by hand", fixture.run_dir,
                                          operation=operation, idle_account=accounts.IdleWorkerAccount.SAVE)

        def assert_saved() -> None:
            self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                             note_file.NumberedAccountLabel("claude", 2))
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
            self.assertEqual((fixture.world.launches, fixture.world.requests), ([], []))
            fixture.stop.assert_not_called()

        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send)):
            self.assertEqual(save("a" * 32), accounts.SessionIdlePaneClosed(worker.id))
            assert_saved()
            with patch.object(moves, "store_file", return_value=authority_store):
                remaining = moves.read_member_move_claims(worker.id).admitted
            self.assertIs(remaining, moves.NoAdmittedMemberMove.NONE)
            self.assertEqual(save("b" * 32), accounts.SessionIdlePaneClosed(worker.id))
            assert_saved()
            _ = staff.set_hold(worker.id, staff.Paused("now", "user", "Fixture pause."))
            self.assertIsInstance(save("c" * 32), stop_results.WorkerKeptStopped)
            assert_saved()
            self.assertIsInstance(save("d" * 32), stop_results.WorkerKeptStopped)
            assert_saved()
        with patch.object(moves, "store_file", return_value=authority_store):
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_a_page_save_to_the_account_of_an_idle_pane_writes_the_pin_and_closes_the_pane(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        worker = fixture.worker(live=False)
        fixture.dispatch(worker, status="completed")
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        self.assertTrue(moves.pin_member(worker.id, "showrunners", "claude2", test_member=False))
        record = staff.StaffSnapshot((fixture.owner, worker))
        outcome = pane_moves.move_worker(worker, record, "claude1", "account move by hand", fixture.run_dir,
                                         operation="a" * 32, idle_account=accounts.IdleWorkerAccount.SAVE)
        self.assertEqual(outcome, accounts.SessionIdlePaneClosed(worker.id))
        self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                         note_file.NumberedAccountLabel("claude", 1))
        self.assertEqual(fixture.world.closed, [("w1:p1", "terminal-w1:p1")])
        self.assertEqual((fixture.world.launches, fixture.world.requests), ([], []))
        fixture.stop.assert_not_called()

    def test_an_idle_worker_keeps_its_pane_when_the_save_selects_the_running_account(self) -> None:

        cases = ("page", "hand", "paused", "exited", "leave", "group", "claim", "superseded")
        for status, case in product(("completed", "active"), cases):
            with self.subTest(status=status, case=case), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests())
                worker = fixture.worker()
                fixture.dispatch(worker, status=status)
                if case == "paused":
                    worker = staff.set_hold(worker.id, staff.Paused("now", "user", "Fixture pause."))
                if case == "exited":
                    worker = staff.set_hold(worker.id, staff.Exited("now", "user", "Fixture exit."))
                selection = role_map.RoleMapChange("showrunners", "claude2", "Fixture selection.", datetime.now(timezone.utc).isoformat())
                changed = replace(selection, label="claude3")
                if case == "superseded" and status == "active":
                    role_map.write_role_map(changed)
                role_map.write_role_map(selection)
                self.assertTrue(moves.pin_member(worker.id, "showrunners", "claude2", test_member=False))
                revision = moves.member_move_revision("showrunners", member=worker.id, test_member=False)
                if case == "claim":
                    prior = moves.MemberMoveRequest("b" * 32, revision, "claude1")
                    _ = moves.queue_member_move(worker.id, prior)
                    admitted = moves.admit_member_move(worker.id, prior, revision)
                    self.assertIsInstance(admitted, moves.MemberMoveClaim)
                    if status == "active":
                        assert isinstance(admitted, moves.MemberMoveClaim)
                        intent = moves.record_member_move_continuation(worker.id, admitted, "Continue the task.")
                        _ = moves.mark_member_move_continued(worker.id, intent)
                if case == "superseded" and status == "active":
                    pin = moves.pin_member

                    def change_selection(member: staff.StaffId, group: role_map.Role, target: str, *,
                                         expected_revision: str, test_member: bool) -> bool:
                        self.assertEqual(expected_revision, revision)
                        role_map.write_role_map(changed)
                        saved = pin(member, group, target, expected_revision=expected_revision, test_member=test_member)
                        self.assertIsInstance(moves.member_pin(member, group, test_member=test_member), moves.FollowMemberGroup)
                        # Restore the selection to check that the original pin still applies.
                        role_map.write_role_map(selection)
                        return saved

                    _ = scope.enter_context(patch.object(moves, "pin_member", side_effect=change_selection))
                elif case == "superseded":
                    _ = scope.enter_context(patch.object(moves, "pin_member", return_value=False))
                record = staff.StaffSnapshot((fixture.owner, worker))
                action = accounts.IdleWorkerAccount.LEAVE if case == "leave" else accounts.IdleWorkerAccount.SAVE
                intent = moves.ExplicitMoveTarget.GROUP_ACCOUNT if case == "group" else moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
                preview = pane_moves.preview_worker(worker, record, "claude1", "account move by hand", fixture.run_dir,
                                                    idle_account=action)
                assert isinstance(preview, stop_results.ClaudeUp), preview
                self.assertIs(preview.start_state, stop_results.ClaudeStartState.ALREADY_RUNNING)
                self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                                 note_file.NumberedAccountLabel("claude", 2))
                _ = scope.enter_context(patch.object(pane_moves, "_admit_worker_move", side_effect=AssertionError))
                for _attempt in range(2):
                    outcome = pane_moves.move_worker(worker, record, "claude1", "account move by hand", fixture.run_dir,
                                                     operation="" if case == "hand" else "a" * 32,
                                                     idle_account=action, intent=intent)
                    if case == "superseded":
                        self.assertEqual(outcome, accounts.SessionMoveRefused(worker.id, moves.MoveSuperseded(worker.id).reason))
                    else:
                        assert isinstance(outcome, stop_results.ClaudeUp), outcome
                        self.assertIs(outcome.start_state, stop_results.ClaudeStartState.ALREADY_RUNNING)
                        self.assertEqual(outcome, stop_results.ClaudeUp(worker.id, "w1:p1", "claude1"))
                    expected = 2 if case in ("leave", "group", "superseded") else 1
                    self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                                     note_file.NumberedAccountLabel("claude", expected))
                    self.assertEqual(moves.member_move_revision("showrunners", member=worker.id, test_member=False), revision)
                    self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
                    self.assertEqual((fixture.world.closed, fixture.world.launches, fixture.world.requests), ([], [], []))
                    self.assertFalse(any(command[:2] == ("agent", "prompt") for command in fixture.world.commands))
                    fixture.stop.assert_not_called()
                    current = staff.by_id(worker.id)
                    assert current is not None
                    self.assertEqual((current.current_session, current.paused, current.exited),
                                     (worker.current_session, worker.paused, worker.exited))

    def exercise_worker_restart(self, fixture: test_accounts.PaneWorkerMoveTests, module: ModuleType, boundary: str) -> None:
        set_test_account("claude2")
        worker = fixture.worker(f"i1716-gomez-4-ordinary-{boundary}")
        fixture.dispatch(worker)
        prompt_boundary = boundary.startswith("prompt")
        owner = fixture.world if prompt_boundary else module
        method = "prompt" if prompt_boundary else "pin_member" if boundary in ("pin-error", "pin-refused") else boundary
        run_boundary = cast(Callable[..., object], getattr(owner, method))
        self.record_pane_receipts(fixture, worker, "claude2")

        def exit_after_boundary(*args: object, **kwargs: object) -> bool:
            if boundary == "prompt-error":
                raise OSError("Fixture transport refused the prompt.")
            if boundary == "pin-error":
                self.assertIsInstance(moves.read_member_move_claims(worker.id).admitted, moves.MemberMoveClaim)
                fixture.stop.assert_not_called()
                raise OSError("Fixture pin write failed.")
            if boundary == "pin-refused":
                self.assertIsInstance(moves.read_member_move_claims(worker.id).admitted, moves.MemberMoveClaim)
                return False
            if boundary not in ("prompt-exit", "prompt-exit-twice"):
                result = run_boundary(*args, **kwargs)
                if boundary == "stop_row":
                    self.assertTrue(result)
            raise SystemExit("Fixture exit at the claim boundary.")

        with patch.object(owner, method, side_effect=exit_after_boundary):
            if boundary == "prompt-error":
                failed = fixture.move("claude2")
                self.assertIsInstance(failed, accounts.GroupMoveStartFailed)
                self.assertIn("continuation unconfirmed", failed.stderr)
            elif boundary == "pin-error":
                failed = fixture.move("claude2")
                self.assertIsInstance(failed, accounts.GroupMoveStartFailed)
                self.assertIn("Fixture pin write failed.", failed.stderr)
            elif boundary == "pin-refused":
                failed = fixture.move("claude2")
                self.assertIsInstance(failed, accounts.GroupMoveStartFailed, failed)
                fixture.stop.assert_not_called()
                self.assertEqual(fixture.world.launches, [])
            else:
                for _ in range(2 if boundary == "prompt-exit-twice" else 1):
                    with self.assertRaisesRegex(SystemExit, "Fixture exit at the claim boundary"):
                        _ = fixture.move("claude2")
                if boundary == "prompt-exit-twice":
                    self.assertEqual([entry for entry in fixture.world.commands if entry[:2] == ("agent", "prompt")], [])
        claims = moves.read_member_move_claims(worker.id)
        if prompt_boundary:
            assert isinstance(claims.admitted, moves.MemberMoveClaim)
            intent = claims.admitted.continuation
            assert isinstance(intent, moves.WorkerContinuationIntent)
            self.assertIs(intent.delivery, moves.ContinuationDelivery.SUBMITTED)
        if boundary == "stop_row":
            self.assertIsInstance(claims.admitted, moves.MemberMoveClaim)
            self.assertEqual([cast(staff.StaffRow, call.args[0]).id for call in fixture.stop.call_args_list], [worker.id])
        if isinstance(claims.admitted, moves.MemberMoveClaim):
            self.assertEqual(claims.admitted.request.account, "claude2")
            operation = claims.admitted.request.operation
        elif isinstance(claims.pending, moves.MemberMoveRequest):
            self.assertEqual(claims.pending.account, "claude2")
            operation = claims.pending.operation
        else:
            operation = next(entry["move_id"] for entry in moves.read_moves()
                             if entry["subject"] == worker.id and entry["kind"] == "requested")

        recovered = fixture.move("claude2")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        entries = [entry for entry in moves.read_moves() if entry["subject"] == worker.id]
        self.assertEqual([(entry["kind"], entry["move_id"]) for entry in entries],
                         [("requested", operation), ("confirmed", operation)])
        prompts = [command for command in fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual(len(prompts), 1)
        self.assertIn("moved from claude1 to claude2", prompts[0][-1])
        self.assertEqual(len(fixture.world.launches), 1)
        self.assertEqual([cast(staff.StaffRow, call.args[0]).id for call in fixture.stop.call_args_list], [worker.id])

    def test_save_replaces_a_move_to_another_account_without_a_prompt(self) -> None:

        stops = {"admitted": (moves, "pin_member"), "saved": (moves, "finish_member_move"),
                 "finished": (pane_moves, "_finish_worker_authority"), "peer": (moves, "finish_authority_member_move"),
                 "unbound": (moves, "bind_authority_member_move"), "group": (moves, "pin_member")}
        for case in ("open", "submitted", "native", *stops):
            with self.subTest(case=case), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests())
                worker = fixture.worker()
                fixture.dispatch(worker)
                now = datetime.now(timezone.utc)
                role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture selection.", now.isoformat()))
                self.assertTrue(moves.pin_member(worker.id, "showrunners", "claude2", test_member=False))
                revision = moves.member_move_revision("showrunners", member=worker.id, test_member=False)
                request = moves.MemberMoveRequest("b" * 32, revision, "claude2")
                if case == "native":
                    request = replace(request, driver=moves.NativeGroupMove(worker.id, worker.current_session))
                authority = moves.store_file()
                if case in ("peer", "unbound"):
                    _ = moves.queue_member_move(worker.id, request)
                    remote = moves.admit_member_move(worker.id, request, revision, source_account="claude1")
                    assert isinstance(remote, moves.MemberMoveClaim)
                    serve = self.use_pane_peer(fixture)
                    _ = scope.enter_context(patch.object(role_map, "is_role_map_host", return_value=False))

                    def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
                        del record_timeout
                        return serve(arguments)

                    _ = scope.enter_context(patch.object(role_map, "ssh_role_map", side_effect=send))
                _ = moves.queue_member_move(worker.id, request)
                old = moves.admit_member_move(worker.id, request, revision, source_account="claude1")
                assert isinstance(old, moves.MemberMoveClaim)
                if case == "submitted":
                    intent = moves.record_member_move_continuation(worker.id, old, "Continue the task.")
                    old = moves.record_member_move_submission(worker.id, intent)
                row = moves.MoveMemberProgress(moves.MoveMember(worker.id, worker.name), moves.MemberMoving(now, "claude2"),
                                               moves.MoveMemberKind.STAFF)
                progress = moves.MoveProgress("b" * 32, "workers", "claude2", "", moves.MoveInitiator.CONSOLE, now, (row,))
                owner = moves.ClaimOwner(2 ** 22 + 1, "1")
                moves.write_move_progress(moves.TrackedMove(progress, owner, now))

                def save(operation: str) -> accounts.SessionMoveOutcome:
                    record = staff.StaffSnapshot((fixture.owner, worker))
                    return pane_moves.move_worker(worker, record, "claude1", "Fixture save.", fixture.run_dir,
                                                  operation=operation)

                if case in stops:
                    module, method = stops[case]
                    with patch.object(module, method, side_effect=SystemExit), self.assertRaises(SystemExit):
                        _ = save("a" * 32)
                    claim = moves.read_member_move_claims(worker.id).admitted
                    if case == "finished":
                        self.assertIs(claim, moves.NoAdmittedMemberMove.NONE)
                    else:
                        assert isinstance(claim, moves.MemberMoveClaim), claim
                        self.assertEqual((claim.source_account, claim.request.account), ("claude1", "claude1"))
                        if case == "unbound":
                            self.assertEqual(claim.authority_generation, 0)
                    before_pin = case in ("admitted", "unbound", "group")
                    self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                                     note_file.NumberedAccountLabel("claude", 2 if before_pin else 1))
                if case == "group":
                    record = staff.StaffSnapshot((fixture.owner, worker))
                    result = pane_moves.move_worker(worker, record, "claude1", "Fixture group.", fixture.run_dir,
                                                    intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT)
                    self.assertEqual(result, stop_results.ClaudeUp(worker.id, "w1:p1", "claude1"))
                    self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
                    self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                                     note_file.NumberedAccountLabel("claude", 2))
                self.assertEqual(save("" if case == "open" else "c" * 32), stop_results.ClaudeUp(worker.id, "w1:p1", "claude1"))
                self.assertEqual(moves.member_pin(worker.id, "showrunners", test_member=False),
                                 note_file.NumberedAccountLabel("claude", 1))
                self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
                self.assertIs(moves.admit_member_move(worker.id, request, revision, previous=old),
                              moves.NoAdmittedMemberMove.NONE)
                with patch.object(moves, "store_file", return_value=authority):
                    self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
                with patch.object(moves, "_live_claude_targets", return_value=set()):
                    visible, = moves.read_move_progress()
                state = visible.members[0].state
                assert isinstance(state, moves.MemberMoveFailed), state
                self.assertEqual((state.target, state.failure_kind), ("claude2", moves.MoveFailureKind.MOVE_ENDED))
                moves.record_ended_moves(owner, Mock(side_effect=AssertionError))
                saved = moves.read_tracked_move(progress.batch_id)
                self.assertIsInstance(saved.progress.members[0].state, moves.MemberMoveFailed)
                self.assertEqual((fixture.world.closed, fixture.world.launches, fixture.world.requests), ([], [], []))
                self.assertFalse(any(command[:2] == ("agent", "prompt") for command in fixture.world.commands))
                fixture.stop.assert_not_called()

    def test_worker_move_confirms_a_prompt_without_a_transcript(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
        set_test_account("claude2")
        worker = fixture.worker("i1716-gomez-8-delayed-receipt")
        fixture.dispatch(worker)
        result = fixture.move("claude2")
        prompt, = [command[3] for command in fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertIn("Account move ID:", prompt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        journal = [entry["kind"] for entry in moves.read_moves() if entry["subject"] == worker.id]
        self.assertEqual(journal, ["requested", "confirmed"])
        self.assertEqual(len(fixture.world.launches), 1)

    def test_only_claude_accepts_a_paste_tag_around_a_submitted_continuation(self) -> None:
        from scripts.production import worker_admission

        cases: tuple[tuple[Literal["claude", "codex"], bool, int], ...] = (
            ("claude", True, 1), ("codex", False, 1), ("codex", True, 2),
        )
        for family, tagged, sends in cases:
            with self.subTest(family=family, tagged=tagged), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
                target = f"{family}2"
                set_test_account(target)
                worker = fixture.worker("i1716-gomez-2-paste", family=family)
                fixture.dispatch(worker)
                with patch.object(moves, "mark_member_move_continued", side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = fixture.move(target)
                claim = moves.read_member_move_claims(worker.id).admitted
                assert isinstance(claim, moves.MemberMoveClaim)
                intent = claim.continuation
                assert isinstance(intent, moves.WorkerContinuationIntent)
                self.assertIs(intent.delivery, moves.ContinuationDelivery.SUBMITTED)
                if family == "codex":
                    transcript = worker_admission.codex_transcript_source(worker.current_session, fixture.root / f".{target}")
                else:
                    transcript = self.continuation_transcript(fixture, worker, target)
                entry = f'<pasted_content id="1">\n{intent.prompt}\n</pasted_content>' if tagged else intent.prompt
                self.save_continuation(transcript, target, entry)

                with patch.object(moves, "finish_member_move", side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = fixture.move(target)
                prompts = [cmd[3] for cmd in fixture.world.commands if cmd[:2] == ("agent", "prompt")]
                self.assertEqual(prompts, [intent.prompt] * sends)
                confirmed = moves.read_member_move_claims(worker.id).admitted
                assert isinstance(confirmed, moves.MemberMoveClaim)
                self.assertEqual(confirmed.continuation, replace(intent, delivery=moves.ContinuationDelivery.CONFIRMED))

    def test_cli_and_accounts_keep_the_move_pending_until_continuation_is_proved(self) -> None:

        for late_receipt in (True, False):
            with self.subTest(late_receipt=late_receipt), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests(test_roles=True, replay_test_move=True))
                set_test_account("claude2")
                worker = fixture.worker(f"i1716-gomez-2-continuation-{late_receipt}")
                fixture.dispatch(worker)
                run = fixture.world.run

                def lose_reply(*arguments: str, deadline: float = math.inf) -> str:
                    reply = run(*arguments, deadline=deadline)
                    if arguments[:2] == ("agent", "prompt"):
                        raise OSError("The prompt reply was lost.")
                    return reply

                transcript = self.continuation_transcript(fixture, worker, "claude2")
                group_move = accounts.move_workers
                reports: list[accounts.GroupMoveStarted | accounts.GroupMoveStartFailed] = []

                def record_result(*args: object, **options: object) -> object:
                    result = cast(Callable[..., object], group_move)(*args, **options)
                    assert isinstance(result, (accounts.GroupMoveStarted, accounts.GroupMoveStartFailed))
                    reports.append(result)
                    return result

                with (patch.object(fixture.world, "run", side_effect=lose_reply),
                      patch.object(accounts, "move_workers", side_effect=record_result),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    code = accounts.main(["move", "workers", "claude2"])
                self.assertEqual(code, 1, output.getvalue() + errors.getvalue())
                self.assertIn("continuation unconfirmed", output.getvalue() + errors.getvalue())
                report, = reports
                self.assertIsInstance(report, accounts.GroupMoveStartFailed, report)
                self.assertIn("continuation unconfirmed", report.stderr)
                claim = moves.read_member_move_claims(worker.id).admitted
                assert isinstance(claim, moves.MemberMoveClaim)
                intent = claim.continuation
                assert isinstance(intent, moves.WorkerContinuationIntent)
                self.assertIs(intent.delivery, moves.ContinuationDelivery.SUBMITTED)
                self.assertIn(claim.request.operation, intent.prompt)
                self.assertEqual(len(fixture.world.launches), 1)
                self.assertEqual([entry["kind"] for entry in moves.read_moves() if entry["subject"] == worker.id],
                                 ["requested"])
                if late_receipt:
                    WorkerGroupAdmissionTests.save_continuation(transcript, "claude2", intent.prompt)
                else:
                    write_text_atomic(transcript, "")
                    self.record_pane_receipts(fixture, worker, "claude2")
                recovered = fixture.move("claude2")
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertEqual(len(fixture.world.launches), 1)
                self.assertEqual([command[3] for command in fixture.world.commands if command[:2] == ("agent", "prompt")],
                                 [intent.prompt] if late_receipt else [intent.prompt, intent.prompt])
                self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
                self.assertEqual([(entry["kind"], entry["move_id"]) for entry in moves.read_moves()
                                  if entry["subject"] == worker.id],
                                 [("requested", claim.request.operation), ("confirmed", claim.request.operation)])


class ProfileWorkerGroupTests(unittest.TestCase):
    failure: str = "The save did not finish. Select Move and save again."

    @contextmanager
    def idle_worker(self, family: staff.NativeFamily = "claude", *, pane: bool = False
                    ) -> Generator[tuple[WorkerSwitchCommandTests, staff.StaffRow]]:
        from scripts.agents.test_worker_switch import WorkerSwitchCommandTests

        with ExitStack() as scope:
            case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
            row = case.worker(family, open_task=False)
            ready = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
            capacity = accounts.ProfileAccountCapacity(ready.label, (ready, replace(ready, label="claude1")))
            with case.connected(row), patch.object(accounts, "profile_account_capacity", return_value=capacity):
                if not pane:
                    case.close_pane(row)
                yield case, row
                self.assertEqual((case.fixture.world.requests, case.prompts), ([], []))

    def check_interrupted_save(self, state: str, account_label: str = "") -> None:
        from scripts.review_links import accounts_page, console

        [(modified, _)] = moves.ordered_profile_submissions()
        with patch.object(next_moves, "read_profile_next_moves", return_value=()):
            _ = accounts.run_queued_profile_moves(datetime.now(timezone.utc))
        [(order, saved)] = moves.ordered_profile_submissions()
        self.assertEqual(order, modified)
        self.assertIsNotNone(saved.ended_ns)
        [receipt], history = console._move_receipts({})  # pyright: ignore[reportPrivateUsage]
        expected = self.failure if state == "failed" else ""
        self.assertEqual((receipt["state"], receipt["reason"]), (state, expected))
        self.assertEqual(receipt.get("short_reason", receipt["reason"]), expected)
        if state == "failed":
            page = accounts_page.role_move_history(history, timezone.utc, {})
            self.assertIn("Not moved.</strong> " + self.failure, page)
            action = "role:" + saved.log_id
            self.assertIn(f'data-clear-move="{action}"', page)
            self.assertIsInstance(console.clear_moves(action), accounts_page.Saved)
            _, remaining = console._move_receipts({})  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(remaining, [])
        report = cast(moves.ModelPreview, json.loads(saved.result))
        self.assertEqual(report.get("members", [])[0].get("short_reason", ""), expected)
        if account_label:
            self.assertEqual(report["account"], account_label)

    def test_interrupted_idle_worker_save_reports_the_pin_and_allows_another_save(self) -> None:
        for step, state in (("pin_member", "failed"), ("finish_profile_submission", "saved")):
            with self.subTest(step=step), self.idle_worker() as (case, row):
                self.assertTrue(moves.pin_member(row.id, "showrunners", "claude1", test_member=False))
                with patch.object(moves, step, side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = case.submit_account(row, "claude2", "interrupted")
                [saved] = moves.profile_submissions()
                with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview) as running:
                    set_model.recover_idle_worker_saves()
                    self.assertEqual(moves.profile_submission_for_request(saved.request_id), running)
                self.check_interrupted_save(state)
                case.save_account(row, "claude2", "again")
                case.assert_account_saved(row, "claude2")

    def test_codex_save_uses_the_group_account(self) -> None:
        for local in (True, False):
            with self.subTest(local=local), self.idle_worker("codex") as (case, row):
                case.set_workers_role("codex2")
                with patch.object(moves, "finish_profile_submission", side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = case.submit_account(row, "codex2", "interrupted")
                def machine(item: staff.StaffRow) -> str:
                    return "" if item.id == row.id else remote.local_machine() if local else "other"

                with patch.object(staff, "member_machine", side_effect=machine):
                    self.check_interrupted_save("saved" if local else "failed")

    def test_repeated_save_ends_after_a_session_change(self) -> None:
        for change in ("before pin", "session", "account"):
            with self.subTest(change=change), self.idle_worker() as (case, row):
                action = case.preview_account(row, "claude2", "interrupted")
                step = "pin_member" if change == "before pin" else "finish_profile_submission"
                with patch.object(moves, step, side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = case.post_account(row, "claude2", "interrupted", action)
                if change == "account":
                    self.assertTrue(moves.pin_member(row.id, "showrunners", "claude1", test_member=False))
                else:
                    row = staff.update_current_session(row.current_session, staff.StaffId(fixture_runtime_id("changed")))
                reply, _ = case.post_account(row, "claude2", "interrupted", action)
                self.assertEqual((reply["state"], reply["reason"]), ("failed", self.failure))
                case.save_account(row, "claude2", "again")

    def test_interrupted_profile_needs_the_account_and_the_open_pane(self) -> None:
        for change in ("remove", "open", "keep"):
            with self.subTest(change=change), self.idle_worker(pane=change == "open") as (case, row):
                scope = moves.ProfileMoveScope("worker", row.id)
                if change == "remove":
                    _ = write_registry(case.registry, {"roles": {"worker.implement": "codex:gpt-test:high"}}, update=True)
                    self.assertTrue(moves.pin_member(row.id, "workers", "codex2", test_member=False,
                                                     action=moves.MemberPinAction.PROFILE))
                    target = moves.ProfileMoveTarget(remove_override=True)
                    stop = patch.object(moves, "pin_member", side_effect=SystemExit)
                elif change == "keep":
                    self.assertTrue(moves.pin_member(row.id, "showrunners", "claude2", test_member=False))
                    target = moves.ProfileMoveTarget("opus", "medium", "claude1")
                    absent = set_model.SessionResult(set_model.SessionState.ABSENT)
                    _ = self.enterContext(patch.object(set_model, "_profile_account_proof", return_value=absent))
                    stop = patch.object(moves, "finish_profile_submission", side_effect=SystemExit)
                else:
                    target = moves.ProfileMoveTarget("opus", "medium")
                    stop = patch.object(set_model, "_update_sessions", side_effect=SystemExit)
                preview = accounts.preview_move(scope, target, "interrupted")
                self.assertTrue(preview["eligible"], preview)
                with stop, self.assertRaises(SystemExit):
                    _ = accounts.apply_move(preview["preview_id"], "interrupted", scope=scope, target=target)
                if change == "keep":
                    self.check_interrupted_save("saved", "claude2")
                else:
                    self.check_interrupted_save("failed")

    def test_newer_finished_save_ends_the_older_request(self) -> None:
        with self.idle_worker() as (case, row):
            with patch.object(moves, "finish_profile_submission", side_effect=SystemExit), self.assertRaises(SystemExit):
                _ = case.submit_account(row, "claude2", "older")
            with patch.object(set_model, "recover_idle_worker_saves"):
                case.save_account(row, "claude2", "newer")
            set_model.recover_idle_worker_saves()
            saved, newer = moves.profile_submissions()
            self.assertEqual((saved.request_id, newer.request_id), ("older", "newer"))
            self.assertEqual(cast(moves.ModelPreview, json.loads(saved.result))["reason"], self.failure)

    def test_malformed_preview_allows_a_queued_move(self) -> None:
        with self.idle_worker() as (case, row):
            scope = moves.ProfileMoveScope("worker", row.id)
            target = moves.ProfileMoveTarget("gpt-test", "high", "codex2")
            with patch.object(moves, "finish_profile_submission", side_effect=SystemExit), self.assertRaises(SystemExit):
                _ = case.submit_account(row, "claude2", "older")
            with moves.claim_profile_submission("bad", moves.profile_submission_inputs(scope, target), "bad", "[]"):
                pass
            now = datetime.now(timezone.utc)
            entry = next_moves.ProfileNextMove("queued", case.registry, scope, target, "codex", next_moves.TargetReset(now), now)
            broken = replace(entry, id="broken")
            receipts = moves.store_file().parent / "profile-move-requests"
            _ = (receipts / f"{sha256(broken.controller_request.encode()).hexdigest()}.json").write_text("{")
            with (patch.object(next_moves, "read_profile_next_moves", return_value=(broken, entry)),
                  patch.object(accounts, "_launch_queued_profile_moves") as launch):
                _ = accounts.run_queued_profile_moves(now, detached=True)
                launch.assert_called_once_with((entry.controller_request,))
            self.assertEqual(cast(moves.ModelPreview, json.loads(next(moves.profile_submissions()).result)).get("status"), "scheduled")

    def test_new_save_closes_the_idle_worker_profile_before_it_changes_the_settings(self) -> None:
        with self.idle_worker() as (case, row):
            with patch.object(moves, "finish_profile_submission", side_effect=SystemExit), self.assertRaises(SystemExit):
                _ = case.move(row, "codex", "interrupted")
            self.assertEqual(case.move(row, "claude", "again", "claude2").exit_code, 0)
            self.assertEqual(member_launch.configured_launch(row.id).account.label, "claude2")
            saved, _ = moves.profile_submissions()
            self.assertEqual(cast(moves.ModelPreview, json.loads(saved.result)).get("status"), "scheduled")
            case.assert_account_saved(row, "claude2")

    def test_live_worker_profile_preview_and_submit_use_the_role_default(self) -> None:
        from scripts.agents import shutdown
        from scripts.message import codex_daemon
        from scripts.production import unit_lookup

        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        registry = fixture.root / "conf/models.conf"
        _ = write_registry(registry, {"roles": {
            "worker.implement": "codex:sol:high", "worker.test": "codex:sol:high",
            "worker.fix": "codex:sol:high", "worker.review": "codex:sol:high",
        }}, update=True)
        initial = registry.read_text()
        _ = write_config_fixture(fixture.root / "conf/set_model.conf")
        scopes: tuple[tuple[str, staff.WorkerRole, str], ...] = (
            ("workers", "impl", "worker"), ("impl", "impl", "worker.implement"), ("test", "test", "worker.test"),
            ("fix", "fix", "worker.fix"), ("review", "review", "worker.review"),
        )
        for scope, role, key in scopes:
            with self.subTest(scope=scope):
                name = "live-" + scope
                worker = replace(fixture.worker(name, live=False), role=staff.KnownWorkerRole(role))
                _ = registry.write_text(initial)
                request = ["set-model", scope, "sol", "medium", "--request-id", f"i1716-gomez-8-live-{scope}"]
                settings = models_registry.LaunchSettings("codex", "gpt-6.2-sol", "medium", "")
                with (staff.supplied_snapshot(staff.StaffSnapshot((worker,))),
                      patch.object(models_registry, "requested_model", return_value=settings),
                      patch.object(unit_lookup, "observed_session_labels",
                                   return_value=session_staff.SessionLabelObservations(())),
                      patch.object(codex_daemon, "read_daemons", return_value=[]),
                      patch.object(remote, "other_machine", side_effect=OSError("No fixture peer.")),
                      patch.object(set_model, "_update_sessions",
                                   return_value={worker.id: set_model.SessionResult(set_model.SessionState.ABSENT)}) as update,
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(shutdown.main([*request, "--dry-run"]), 0, errors.getvalue())
                    preview = cast(dict[str, object], json.loads(output.getvalue()))
                    self.assertTrue(preview["eligible"], preview)
                    self.assertEqual(registry.read_text(), initial)
                    self.assertEqual(shutdown.main([*request, "--preview-id", str(preview["preview_id"])]), 0,
                                     errors.getvalue())
                passed_rows = cast(list[staff.StaffRow], update.call_args.args[0])
                self.assertEqual([row.id for row in passed_rows], [worker.id])
                saved = models_registry.parse_registry(registry.read_text())
                self.assertEqual(saved["roles"][key], "codex:sol:medium")

    def test_live_set_model_keeps_the_account_usage_errors(self) -> None:
        from scripts.agents import shutdown

        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        registry = fixture.root / "conf/models.conf"
        live = fixture.owner
        before = registry.read_bytes()
        forms = (
            (("--account", "claude2", "--request-id", "request"), "the following arguments are required: MODEL"),
            (("opus", "high", "--account", "claude2", "--preview-id", "preview"),
             "Use --account with --dry-run, with MODEL, or with the --request-id and --preview-id of a saved move"),
        )
        for selector in (live.name, live.id):
            for args, message in forms:
                with (self.subTest(selector=selector, args=args), staff.supplied_snapshot(staff.StaffSnapshot((live,))),
                      patch.object(staff, "authority_snapshot", side_effect=AssertionError("Read staff authority.")),
                      patch.object(moves, "profile_submission_for_request", return_value=None),
                      redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
                    try:
                        status = shutdown.main(["set-model", "units", "--member", selector, *args])
                    except SystemExit as error:
                        status = error.code
                self.assertEqual((status, output.getvalue()), (2, ""))
                self.assertIn(message, errors.getvalue())
        self.assertEqual(registry.read_bytes(), before)

    @staticmethod
    def profile_registry(fixture: test_accounts.PaneWorkerMoveTests, family: staff.NativeFamily) -> Path:
        registry = fixture.root / "conf/models.conf"
        model = "opus" if family == "claude" else "gpt-test"
        return write_registry(registry, {"roles": {
            "producer": "claude:fable:high", "showrunner": "claude:opus:high", "unit": "claude:opus:xhigh",
            "worker": "codex:sol:high", "worker.implement": f"{family}:{model}:high",
            "designer": "codex:astra:xhigh", "design_reviewer": "codex:astra:xhigh",
        }}, update=True)

    def test_a_paused_worker_saves_the_profile_for_its_next_authorized_start(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True))
        set_test_account("codex2")
        worker = fixture.worker("i1716-gomez-2-paused-worker", live=False)
        fixture.dispatch(worker, status="completed")
        _ = self.profile_registry(fixture, "claude")
        at = datetime.now(timezone.utc).isoformat()
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool.", at))
        held = staff.set_hold(worker.id, staff.Paused(at, "", "Fixture pause."))
        scope = set_model.ProfileMoveScope("workers", worker.id)
        request = "i1716-gomez-2-paused-profile"
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex2")
        with patch.object(stop_resume, "stop", side_effect=AssertionError("The worker is paused.")):
            wrong = replace(target, account="claude2")
            before = fixture.fixture.staff_state()
            rejected = accounts.preview_move(scope, wrong, request)
            self.assertFalse(rejected["eligible"])
            with self.assertRaises(ValueError):
                _ = accounts.apply_move(rejected["preview_id"], request, scope=scope, target=wrong)
            self.assertEqual(fixture.fixture.staff_state(), before)
            preview = accounts.preview_move(scope, target, request)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "scheduled"), result.report)
        self.assertEqual(staff.by_id(worker.id), held)
        self.assertEqual(fixture.world.launches, [])
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        launch = member_launch.configured_launch(worker.id)
        self.assertEqual((launch.account.label, launch.model, launch.effort), ("codex2", "gpt-test", "high"))

    def test_queued_profile_uses_the_now_controller_and_reuses_its_receipt(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True))
        set_test_account("codex2")
        worker = fixture.worker("i1716-fixture-queued-worker", live=False)
        fixture.dispatch(worker, status="completed")
        registry = self.profile_registry(fixture, "claude")
        now = datetime.now(timezone.utc)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool.", now.isoformat()))
        _ = staff.set_hold(worker.id, staff.Paused(now.isoformat(), "", "Fixture pause."))
        choice = accounts.PickReason("codex2", accounts.NoWindow(), accounts.NoWindow(), "picked", has_room=True)
        entry = next_moves.ProfileNextMove("queued-fixture", registry, moves.ProfileMoveScope("worker", worker.id),
            moves.ProfileMoveTarget("gpt-test", "high", "codex2"), "codex", next_moves.TargetReset(now), now)
        row = accounts.StatusRow("codex2", "codex", str(fixture.root / ".codex2"), "fixture@example.invalid",
                                 (), 0, now, 0, "", False, now - timedelta(minutes=1),
                                 agent_accounts.UsageReadOutcome.OK, now)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, now)
        with (patch.object(next_moves, "next_moves_file", return_value=fixture.root / "next_moves.json"),
              patch.object(accounts, "read_status", return_value=reading) as read,
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ())) as capacity,
              patch.object(stop_resume, "stop", side_effect=AssertionError("The fixture worker is paused.")),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)})):
            with next_moves.next_moves_lock():
                next_moves.write_next_moves((), profiles=(entry,))
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 1)
            self.assertIn("waiting for quota after the reset", errors.getvalue())
            read.assert_called_once_with(source=accounts.RefreshResetUsage("codex2", now, False),
                                         include_upcoming_move_lines=False)
            capacity.assert_not_called()
            self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))
            read.return_value = replace(reading, rows=(
                replace(row, read_at=now, weekly_left_percent=65, resets_at=accounts.StatusUnavailable(),
                        stored_weekly_reset=now),))
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 1)
            self.assertIn("waiting for quota after the reset", errors.getvalue())
            capacity.assert_not_called()
            read.return_value = replace(reading, rows=(replace(row, read_at=now, resets_at=now + timedelta(days=7)),))
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 1)
            self.assertIn("no capacity", errors.getvalue())
            self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))
            self.assertEqual(next_moves.read_profile_next_moves(), (entry,))
            ready = accounts.ProfileAccountCapacity("codex2", (choice,))
            unavailable = accounts.ProfileAccountCapacity("", ())
            for readings in ([ready, unavailable], [ready, ready, unavailable]):
                capacity.side_effect = readings
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 1, errors.getvalue())
                self.assertIsNone(moves.profile_submission_for_request(entry.controller_request))
            capacity.side_effect = None
            capacity.return_value = ready
            read.return_value = replace(reading, rows=(
                replace(row, read_at=now, weekly_left_percent=65, resets_at=accounts.StatusUnavailable()),))
            self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 0)
            saved = moves.profile_submission_for_request(entry.controller_request)
            self.assertIsNotNone(saved)
            read.reset_mock()
            with patch.object(accounts, "preview_move", side_effect=AssertionError("A retry made a new preview.")):
                self.assertEqual(accounts.main(["run-queued-profile", entry.id]), 0)
            read.assert_not_called()
            self.assertEqual(moves.profile_submission_for_request(entry.controller_request), saved)
            launch = member_launch.configured_launch(worker.id)
        self.assertEqual((launch.account.label, launch.model, launch.effort), ("codex2", "gpt-test", "high"))

    def test_same_family_profile_waits_for_the_account_and_recovers_publication(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True))
        worker = fixture.worker("i1716-fixture-combined-worker")
        fixture.dispatch(worker, status="active")
        registry = self.profile_registry(fixture, "claude")
        before = registry.read_bytes()
        _ = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        scope = moves.ProfileMoveScope("worker", worker.id)
        target = moves.ProfileMoveTarget("opus", "medium", "claude2")
        nonce = "same-family-fixture"
        route = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude2"), "codex2",
                                 test=role_map.TestAccounts(claude="claude2"))
        old_account = set_model.SessionResult(set_model.SessionState.CONFIRMED, account="claude1")
        new_account = replace(old_account, account="claude2")
        with (patch.object(accounts, "read_authoritative_role_map", return_value=route),
              patch.object(accounts, "check_profile_switch_account"),
              patch.object(set_model, "_profile_account_proof", return_value=old_account) as proof,
              patch.object(set_model, "_apply_named_edit") as publish,
              patch.object(accounts, "move_profile_account",
                           return_value=accounts.SessionMoveRefused(worker.id, "Fixture stop refused.")) as move):
            preview = accounts.preview_move(scope, target, nonce)
            self.assertTrue(preview["eligible"], preview)

            def submit() -> moves.ProfileMoveResult:
                return accounts.apply_move(preview["preview_id"], nonce, scope=scope, target=target)

            refused = submit()
            self.assertEqual(refused.report.get("status"), "pending")
            self.assertEqual([item.get("short_reason") for item in refused.report.get("members", [])], ["Fixture stop refused."])
            publish.assert_not_called()
            self.assertEqual(registry.read_bytes(), before)

            def move_account(*_: object) -> stop_results.ClaudeUp:
                self.assertEqual(registry.read_bytes(), before)
                proof.return_value = new_account
                return stop_results.ClaudeUp(worker.id, "w1:p1", "claude2")

            move.side_effect = move_account
            publish.side_effect = OSError("Fixture publication interrupted.")
            with self.assertRaisesRegex(OSError, "publication interrupted"):
                _ = submit()
            self.assertEqual(move.call_count, 2)
            publish.side_effect = None
            publish.return_value = 0
            recovered = submit()
            self.assertEqual(recovered.report.get("status"), "confirmed")
            self.assertEqual(recovered.report.get("observed_account"), "claude2")
            self.assertEqual(move.call_count, 2)
            self.assertEqual(submit(), recovered)

    def test_profile_account_move_uses_native_proof_and_keeps_completed_work(self) -> None:

        from scripts.herdr.test_worker_panes import PaneWorld
        from scripts.lib.test_models_registry import claude_catalog_environment

        for condition in ("lost-progress", "wrong-account", "idle", "live"):
            with self.subTest(condition=condition), ExitStack() as stack:
                fixture = set_up_fixture(stack.callback, test_accounts.PaneWorkerMoveTests(test_roles=condition != "live"))
                world = cast(object, fixture.world)
                assert isinstance(world, PaneWorld)
                _ = stack.enter_context(world.process_starts())
                catalog = claude_catalog_environment(fixture.account_home("claude2"), {"opus": "claude-opus-4-8"})
                _ = cast(object, stack.enter_context(patch.dict(os.environ, {"PATH": catalog["PATH"]})))
                self.exercise_profile_account_move(fixture, condition)

    def exercise_profile_account_move(self, fixture: test_accounts.PaneWorkerMoveTests, condition: str) -> None:
        from scripts.message import codex_daemon
        from scripts.production import unit_lookup

        set_test_account("claude2")
        worker = fixture.worker("live-worker" if condition == "live" else f"i1716-gomez-2-account-{condition}")
        fixture.dispatch(worker, status="completed" if condition == "idle" else "active")
        WorkerGroupAdmissionTests.record_pane_receipts(fixture, worker, "claude2")
        _ = self.profile_registry(fixture, "claude")
        pane = "w1:p1"
        source = fixture.account_home("claude1")
        for row in (worker, fixture.owner):
            _ = staff.set_home(row.id, staff.SessionHome(source))
        pid = fixture.world.foreground[pane][0]
        fixture.world.processes[pid].environment["CLAUDE_CONFIG_DIR"] = str(source)
        at = datetime.now(timezone.utc).isoformat()
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture group.", at))
        scope = set_model.ProfileMoveScope("workers", worker.id)
        target = set_model.ProfileMoveTarget(account="claude2")
        request = worker.name + "-request"
        real_move = accounts.move_profile_account
        executions: list[str] = []

        def observed_pane(*, probe_address: bool) -> session_staff.SessionLabelObservations:
            self.assertFalse(probe_address)
            if not fixture.world.launches:
                return session_staff.SessionLabelObservations(())
            live_pid = fixture.world.foreground[pane][0]
            native = fixture.world.processes[live_pid]
            place = herdr.HerdrPlace(fixture.world.session, pane)
            live = session_staff.LiveClaude(worker.name, native.current_identity, "", live_pid)
            label = session_staff.LabeledSession(worker.name, live, place,
                session_staff.ObservedProcess(live_pid, "claude"), session_staff.LiveSession(native.current_identity),
                generation=session_staff.ProvedProcessGeneration(live_pid, native.started))
            return session_staff.SessionLabelObservations((label,))

        def move(row: staff.StaffRow, record: staff.StaffSnapshot, account: str, operation: str,
                 previous: str) -> accounts.SessionMoveOutcome:
            executions.append(operation)
            outcome = real_move(row, record, account, operation, previous)
            if condition == "wrong-account":
                assert isinstance(outcome, stop_results.ClaudeUp), outcome
                destination_pid = fixture.world.foreground[outcome.pane_id][0]
                process = fixture.world.processes[destination_pid]
                self.assertEqual(process.current_identity, worker.current_session)
                process.environment["CLAUDE_CONFIG_DIR"] = str(source)
            return outcome

        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (patch.object(fixture.world, "command_footer", return_value=("Opus 4.8 high",)),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("claude2", (choice,))),
              patch.object(unit_lookup, "observed_session_labels", side_effect=observed_pane),
              patch.object(codex_daemon, "read_daemons", return_value=[]),
              patch.object(accounts, "move_profile_account", side_effect=move)):
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual(preview.get("actual_account"), "claude1")

            def submit() -> set_model.ProfileMoveResult:
                return accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)

            if condition == "lost-progress":
                with (patch.object(moves, "record_profile_submission_progress",
                                   side_effect=SystemExit("Fixture exit before saving progress.")),
                      self.assertRaisesRegex(SystemExit, "Fixture exit before saving progress")):
                    _ = submit()
                self.assertEqual(fixture.world.stops, [worker.current_session])
                self.assertEqual(len(fixture.world.launches), 1)
            result = submit()
            if condition == "wrong-account":
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                self.assertIn("native account", result.report["reason"])
                self.assertNotIn("observed_account", result.report)
                self.assertNotIn("observed_profile", result.report)
            else:
                self.assertEqual(result.exit_code, 0, result.report)
                self.assertEqual(submit(), result)
            self.assertEqual(executions, [result.report.get("operation_id")])
        if condition == "idle":
            self.assertEqual(result.report.get("status"), "scheduled")
            self.assertNotIn(pane, fixture.world.locations)
            self.assertEqual(fixture.world.launches, [])
            opened = worker_panes.start_or_resume(fixture.owner.id, staff.WorkerName.parse(worker.name), "impl")
            self.assertIsInstance(opened, worker_panes.OpenWorker)
            launch, = fixture.world.requests
            self.assertEqual(launch[2]["CLAUDE_CONFIG_DIR"], str(fixture.account_home("claude2")))
        else:
            self.assertEqual(fixture.world.stops, [worker.current_session])
            self.assertEqual(len(fixture.world.launches), 1)
            prompts = [command for command in fixture.world.commands if command[:2] == ("agent", "prompt")]
            self.assertEqual(len(prompts), 1)
            if condition == "lost-progress":
                self.assertEqual((result.report.get("status"), result.report.get("observed_account")), ("confirmed", "claude2"))

    def test_profile_group_moves_only_the_ordinary_worker_in_each_direction(self) -> None:

        cases: tuple[tuple[staff.NativeFamily, str], ...] = (
            ("claude", "normal"), ("codex", "normal"), ("codex", "destination-exits"), ("codex", "newer-request"),
            ("codex", "missing-history"), ("codex", "publish-unavailable"), ("codex", "implicit-request"),
        )
        for family, condition in cases:
            with self.subTest(source=family, condition=condition), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests(test_roles=True))
                self.exercise_profile_group(fixture, family, condition=condition)

    def exercise_profile_group(self, fixture: test_accounts.PaneWorkerMoveTests, family: staff.NativeFamily, *,
                               condition: str) -> None:
        from scripts.agents import catch_up, shutdown_record
        from scripts.agents.test_stop_resume import ProfileSwitchPeer
        from scripts.herdr.test_worker_panes import PaneWorld
        from scripts.lib import session_folder
        from scripts.lint.memory_test_support import copy_config_file_fixture
        from scripts.production import worker_admission

        world = cast(object, fixture.world)
        assert isinstance(world, PaneWorld)

        worker = fixture.worker(f"i1716-gomez-2-ordinary-{family}", family=family)
        fixture.world.locations["w1:p1"]["agent_status"] = "working" if family == "claude" else "idle"
        jobs: list[staff.StaffRow] = []
        for index, role in enumerate(("designer", "reviewer"), start=2):
            name = f"i1716-gomez-2-{role}-{family}"
            identity = staff.native_id(fixture_runtime_id(name))
            job = staff.ensure_worker(identity, name, fixture.owner.id)
            fixture.world.add(job, f"w1:p{index}", family=family)
            job = staff.by_id(job.id)
            assert job is not None
            jobs.append(job)

        state_path = fixture.run_dir / "progress_history_state.json"
        passes: dict[str, object] = {}
        state: dict[str, object] = {}
        for row, role in zip((worker, *jobs), ("impl", "astra-designer", "astra-reviewer")):
            fixture.dispatch(row, role)
            state = cast(dict[str, object], json.loads(state_path.read_text()))
            passes.update(cast(dict[str, object], state["pass"]))
        state["pass"] = passes
        write_text_atomic(state_path, json.dumps(state))

        configuration = fixture.root / "conf"
        with (configuration / "staff.conf").open("a", encoding="utf-8") as settings:
            _ = settings.write("# range: 1..\ndelivery_receipt_days=7\n")
        timeout_override = "start_seconds=0.05\n" if family == "claude" else ""
        _ = write_config_fixture(configuration / "shutdown.conf", timeout_override)
        destination_root = fixture.root / "session-folders"
        destination_root.mkdir()
        registry = self.profile_registry(fixture, family)
        _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/catch_up.conf",
                                     configuration / "catch_up.conf")
        at = datetime.now(timezone.utc)
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture group.", at.isoformat()))
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", at.isoformat()))
        old = staff.by_id(worker.id)
        assert old is not None
        backend = staff.backend(old)
        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
        transcript = worker_admission.transcript_source(old, backend)
        assignment = "Continue this private assignment.\n" + "x" * 160_000
        if family == "codex":
            history = (
                {"type": "compacted"},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": assignment}]}},
            )
            summary = "The Codex summary is encrypted."
        else:
            summary = "Private Claude compaction summary."
            history = (
                {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": summary}},
                {"type": "user", "message": {"role": "user", "content": assignment}},
            )
        with transcript.open("a", encoding="utf-8") as stream:
            for entry in history:
                _ = stream.write(json.dumps(entry) + "\n")
        if family == "claude":
            old_group, old_pin = "showrunners", "claude1"
        else:
            old_group, old_pin = "workers", "codex1"
        set_test_account(old_pin)
        _ = moves.pin_member(old.id, old_group, old_pin, test_member=True, action=moves.MemberPinAction.ROLLBACK)
        old = staff.publish_owner(old, old.current_session, family, remote.local_machine(), started_at=at)
        active_owner = staff.resolve_owner(staff.snapshot(), old.id)
        assert isinstance(active_owner, staff.StaffOwner), active_owner
        notice = "fixture-profile-notice"
        delivery = staff.reserve_delivery(active_owner, notice)
        assert isinstance(delivery, staff.DeliveryReservation), delivery
        self.assertTrue(staff.start_delivery(delivery))
        self.assertTrue(staff.mark_delivery_proof(delivery, "accepted"))
        dispatch_path = worker_admission.switch_record_path(fixture.run_dir, old.name)
        dispatch_id = "dispatch-" + old.name
        saved_dispatch = {"assignment_id": dispatch_id, "dispatch_state": worker_admission.SwitchState.ASSIGNMENT_ACCEPTED,
                          "staff_id": old.id}
        write_text_atomic(dispatch_path, json.dumps(saved_dispatch))
        restart_record = fixture.root / "profile-restart.json"
        with patch.object(shutdown_record, "record_path", return_value=restart_record):
            shutdown_record.save([old.id])
        pending = moves.LatestMoveRequest("e" * 32, old_pin, source_account=old_pin)
        moves.write_latest_request(old.current_session, pending, name=old.name)
        saved = moves.read_latest_request(old.current_session)
        assert isinstance(saved, moves.LatestMoveRequest)
        before = (fixture.fixture.staff_state(), registry.read_bytes(), state_path.read_bytes())
        job_rows = tuple(staff.by_id(job.id) for job in jobs)
        job_processes = {pane: fixture.world.foreground[pane] for pane in ("w1:p2", "w1:p3")}
        target_family: staff.NativeFamily = "codex" if family == "claude" else "claude"
        target = "codex2" if target_family == "codex" else "claude2"
        set_test_account(target)
        model = "gpt-test" if target_family == "codex" else "opus"
        profile_scope = set_model.ProfileMoveScope("workers")
        desired = set_model.ProfileMoveTarget(model, "high", target)
        request = "i1716-gomez-2-group-" + family
        pane = "w1:p1"
        destinations: list[staff.StaffId] = []
        admitted_operations: list[str] = []
        stops: list[str] = []
        accepted: list[str] = []
        codex_submissions: list[str] = []
        account_unproved = family == "claude"
        visible_codex_profile = "gpt-test high"
        proved_publications: list[staff.StaffId] = []
        peer = ProfileSwitchPeer(fixture.root)
        publish_owner = staff.publish_switch_owner
        actual_start = restart.start_profile_destination
        save_journal = stop_resume.ProfileSwitchJournal.save
        interrupted: list[stop_resume.ProfileSwitchStep] = []
        newer = moves.LatestMoveRequest("f" * 32, "claude3", source_account=target)
        destination_request: list[moves.PendingMoveRequest] = []
        checkpoints = (
            stop_resume.ProfileSwitchStep.ADMITTED, stop_resume.ProfileSwitchStep.FENCED,
            stop_resume.ProfileSwitchStep.STOPPED, stop_resume.ProfileSwitchStep.PANE_RESERVED,
            stop_resume.ProfileSwitchStep.DESTINATION_PROVED, stop_resume.ProfileSwitchStep.WORK_CONFIRMED,
        ) if family == "codex" and condition == "normal" else ()
        if condition == "newer-request":
            checkpoints = (stop_resume.ProfileSwitchStep.DESTINATION_PROVED,)
        if condition == "implicit-request":
            checkpoints = (stop_resume.ProfileSwitchStep.STOPPED,)

        def find_history(reference: str) -> Path:
            if condition == "missing-history":
                raise catch_up.NoSavedTranscript(reference)
            return transcript

        def publish_destination(fenced: staff.StaffRow, destination: staff.StaffId, proof: staff.NativeOwnerStart, *,
                                home: staff.SessionHome,
                                code_mode: staff.CodeMode | staff.NoCodeMode | staff.UnchangedCodeMode =
                                staff.UnchangedCodeMode.CURRENT) -> staff.StaffRow:
            proved_publications.append(destination)
            if condition == "publish-unavailable" and len(proved_publications) == 1:
                raise OSError("Fixture publication failed after destination proof.")
            return publish_owner(fenced, destination, proof, home=home, code_mode=code_mode)

        def save_then_exit(journal: stop_resume.ProfileSwitchJournal, path: Path) -> None:
            save_journal(journal, path)
            if condition == "newer-request" and journal.step is stop_resume.ProfileSwitchStep.DESTINATION_PROVED and not destination_request:
                moves.write_latest_request(journal.destination, newer, name=old.name)
                saved_destination = moves.read_pending_move_request(journal.destination)
                assert isinstance(saved_destination, moves.PendingMoveRequest), saved_destination
                destination_request.append(saved_destination)
            if journal.step in checkpoints and journal.step not in interrupted:
                interrupted.append(journal.step)
                raise SystemExit("Fixture exit after journal save.")

        def stop_source(identity: str, kind: str, **options: object) -> stop_results.Stopped:
            del options
            self.assertEqual((identity, kind), (old.current_session, family))
            self.assertIsInstance(staff.resolve_owner(staff.snapshot(), old.id), staff.OwnerFenced)
            stops.append(identity)
            pid = fixture.world.foreground["w1:p1"][0]
            world.end_agent("w1:p1")
            return stop_results.Stopped(identity, pid)

        def start(launch: restart.ProfileSwitchLaunch, selected: str, client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertEqual(selected, pane)
            self.assertEqual(launch.member.id, old.id)
            claim = moves.read_member_move_claims(old.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertEqual(claim.request.account, target)
            admitted_operations.append(claim.request.operation)
            for job in jobs:
                saved = moves.read_member_move_claims(job.id)
                self.assertIs(saved.pending, moves.NoPendingMemberMove.NONE)
                self.assertIs(saved.admitted, moves.NoAdmittedMemberMove.NONE)
            proved = actual_start(launch, selected, client, started_at=started_at)
            peer.prove(old.id, proved, launch.home)
            return proved

        def pane_activity(selected: str) -> herdr.PaneAtShell | herdr.PaneRunning:
            return herdr.PaneRunning((target_family,)) if selected in fixture.world.foreground else herdr.PaneAtShell()

        def launch_fixture(name: str, location: herdr.ExistingPane, environment: herdr.PreparedAgentEnvironment,
                           kind: str, arguments: list[str], opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt,
                           timeout: int, *, agent: str, client: herdr.Herdr,
                           configured: member_launch.ConfiguredLaunch,
                           agent_name: str | herdr.AgentNameSource) -> herdr.AgentLaunched:
            self.assertIs(client, fixture.world)
            return fixture.world.launch(name, location, environment, kind, arguments, opening, timeout,
                                        agent=agent, agent_name=agent_name, configured=configured)

        def foreground(selected: str, kind: staff.NativeFamily) -> herdr.ForegroundLaunch:
            self.assertEqual((selected, kind), (pane, target_family))
            pid, _, arguments = fixture.world.foreground[pane]
            process = fixture.world.processes[pid]
            identity = staff.native_id(process.identity.id)
            if not destinations:
                destinations.append(identity)
            self.assertEqual(destinations, [identity])
            variable = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
            self.assertEqual(Path(process.environment[variable]).name, f".{target}")
            if account_unproved:
                raise herdr_types.HerdrFailure("Fixture destination process evidence is unavailable.")
            if kind == "codex":
                process = replace(process, identity=pane_reader.PaneSessionReport(identity))
            return herdr.ForegroundLaunch(process, pid, str(world.launch_directories[0]), arguments)

        def live_process(selected: str, kind: staff.NativeFamily, timeout: float) -> pane_reader.NativeAgentProcess:
            self.assertGreater(timeout, 0)
            return foreground(selected, kind).process

        def footer(selected: str, terminal: str, *, target: str, codex: bool,
                   owner_kind: staff.Kind | None = None) -> tuple[str, ...]:
            del owner_kind
            self.assertEqual((selected, target, codex), (pane, destinations[0], target_family == "codex"))
            self.assertEqual(terminal, fixture.world.locations[pane]["terminal_id"])
            return (visible_codex_profile if codex else "Opus 4.8 high",)

        def check_prompt(selected: str, prompt: str, identity: str) -> None:
            self.assertEqual(selected, pane)
            self.assertEqual(identity, destinations[0])
            source_ref = ("codex:" if family == "codex" else "session:") + old.current_session
            self.assertIn("scripts/agents/catch_up.py", prompt)
            self.assertIn(f"{source_ref} --since-compaction", prompt)
            self.assertIn("offset and limit", prompt)
            self.assertIn("If the source transcript is missing, continue with the saved work.", prompt)
            match = re.search(r"save its output to (.+\.txt)\.", prompt)
            assert match is not None
            path = Path(match.group(1))
            self.assertTrue(path.is_relative_to(fixture.root))
            self.assertFalse(path.exists(), "The switch read the source history for the destination.")
            self.assertEqual(staff.by_current_session(destinations[0]), staff.by_id(old.id))
            self.assertEqual(shutdown_record.read(), [old.id])
            self.assertIn(dispatch_id, prompt)

        def accept(selected: str, opening: herdr.OpeningPrompt, since: datetime, timeout: int) -> herdr.PromptSubmitOutcome:
            self.assertEqual(target_family, "claude")
            self.assertGreater(timeout, 0)
            if condition == "destination-exits" and len(fixture.world.launches) == 1:
                self.assertEqual(staff.by_current_session(destinations[0]), staff.by_id(old.id))
                world.end_agent(selected)
                return herdr.PromptNotSubmitted("The destination exited before it accepted work.")
            check_prompt(selected, opening.text, destinations[0])
            accepted.append(opening.text)
            return herdr.PromptSubmitted(since)

        def send_codex(selected: str, prompt: str, *, target: str) -> None:
            self.assertEqual(target_family, "codex")
            check_prompt(selected, prompt, target)
            codex_submissions.append(prompt)
            append_codex_turn(target, "A different user turn.")

        def append_codex_turn(target: str, prompt: str) -> None:
            path = fixture.root / ".codex2" / "sessions" / f"{target}.jsonl"
            entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "type": "event_msg",
                     "payload": {"type": "user_message", "message": prompt}}
            with path.open("a", encoding="utf-8") as stream:
                _ = stream.write(json.dumps(entry) + "\n")

        with (ExitStack() as stack,
              patch.dict(os.environ, {"USER_ZONE": "UTC", session_folder.ROOT_ENV: str(destination_root)})):
            _ = stack.enter_context(peer.connected())
            _ = stack.enter_context(patch.object(shutdown_record, "record_path", return_value=restart_record))
            history_read = stack.enter_context(patch.object(catch_up, "find_transcript", side_effect=find_history))
            new_tab = stack.enter_context(patch.object(restart, "profile_switch_pane"))
            queue_move = stack.enter_context(patch.object(moves, "queue_member_move", wraps=moves.queue_member_move))
            edit_profile = stack.enter_context(patch.object(models_registry, "apply_profile_edit", wraps=models_registry.apply_profile_edit))
            for module, method, callback in (
                (stop_resume, "stop", stop_source),
                (restart, "start_profile_destination", start),
                (herdr, "launch_prepared_agent", launch_fixture),
                (fixture.world, "pane_activity", pane_activity),
                (fixture.world, "foreground_launch", foreground),
                (fixture.world, "native_pane_process", live_process),
                (fixture.world, "command_footer", footer),
                (fixture.world, "submit_opening_prompt", accept),
                (fixture.world, "prompt", send_codex),
                (staff, "publish_switch_owner", publish_destination),
            ):
                _ = stack.enter_context(patch.object(module, method, side_effect=callback))
            _ = stack.enter_context(patch.object(worker_panes, "codex_start_session"))
            _ = stack.enter_context(patch.object(models_registry, "claude_model", return_value="claude-opus-4-8"))
            _ = cast(object, stack.enter_context(patch.object(stop_resume.ProfileSwitchJournal, "save", new=save_then_exit)))
            preview = accounts.preview_move(profile_scope, desired, request)
            self.assertTrue(preview["eligible"], preview)
            candidate, = preview.get("members", [])
            self.assertEqual((candidate["owner"], candidate["account"]), (old.id, target))
            self.assertEqual((fixture.fixture.staff_state(), registry.read_bytes(), state_path.read_bytes()), before)
            self.assertEqual(fixture.world.launches, [])
            self.assertEqual(stops, [])
            self.assertEqual(accepted, [])

            def submit() -> set_model.ProfileMoveResult:
                if condition != "implicit-request":
                    return accounts.apply_move(preview["preview_id"], request, scope=profile_scope, target=desired)
                with redirect_stdout(io.StringIO()) as output:
                    code = set_model.run("workers", model, "high", member=old.name)
                return set_model.ProfileMoveResult(cast(set_model.ModelPreview, json.loads(output.getvalue())), code)

            for step in checkpoints:
                try:
                    missed = submit()
                except SystemExit as error:
                    self.assertEqual(str(error), "Fixture exit after journal save.")
                    self.assertEqual(interrupted[-1], step)
                else:
                    self.fail(f"Expected an interruption after {step.value}. Got {missed.report}.")
            result = submit()
            if condition == "publish-unavailable":
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                self.assertIn("publication failed after destination proof", result.report["reason"])
                self.assertIsInstance(staff.resolve_owner(staff.snapshot(), old.id), staff.OwnerFenced)
                self.assertEqual((len(fixture.world.launches), accepted), (1, []))
                result = submit()
            if condition == "destination-exits":
                self.assertNotEqual(result.exit_code, 0, result.report)
                self.assertIn("continuation unconfirmed", result.report["reason"])
                self.assertEqual(shutdown_record.read(), [old.id])
                self.assertEqual(accepted, [])
                result = submit()
            if account_unproved:
                self.assertNotEqual(result.exit_code, 0, result.report)
                self.assertEqual(result.report["reason"], "Fixture destination process evidence is unavailable.")
                self.assertEqual(accepted, [])
                self.assertIsInstance(staff.resolve_owner(staff.snapshot(), old.id), staff.OwnerFenced)
                account_unproved = False
                self.assertEqual(shutdown_record.read(), [old.id])
                self.assertTrue(staff.confirm_delivery(delivery))
                regressed = {**saved_dispatch, "dispatch_state": worker_admission.SwitchState.CREATION_INTENT_RECORDED}
                write_text_atomic(dispatch_path, json.dumps(regressed))
                result = accounts.apply_move(preview["preview_id"], request, scope=profile_scope, target=desired)
                self.assertNotEqual(result.exit_code, 0, result.report)
                self.assertIn("dispatch", result.report["reason"])
                self.assertEqual(accepted, [])
                self.assertEqual(shutdown_record.read(), [old.id])
                write_text_atomic(dispatch_path, json.dumps(saved_dispatch))
                shutdown_record.remove_started([old.id])
                result = accounts.apply_move(preview["preview_id"], request, scope=profile_scope, target=desired)
                self.assertNotEqual(result.exit_code, 0, result.report)
                self.assertIn("no Codex user turn confirms the continuation", result.report["reason"])
                self.assertEqual(accepted, [])
                self.assertEqual(shutdown_record.read(), [old.id])
                received, = codex_submissions
                append_codex_turn(destinations[0], received)
                result = accounts.apply_move(preview["preview_id"], request, scope=profile_scope, target=desired)
                self.assertEqual(codex_submissions, [received])
                self.assertEqual(result.exit_code, 0, result.report)
                accepted.append(received)
            self.assertEqual(result.exit_code, 0, result.report)
            if condition != "implicit-request":
                self.assertEqual(submit(), result)
            history_read.assert_not_called()
            new_tab.assert_not_called()
            self.assertEqual(shutdown_record.read(), [])

        moved, = result.report.get("members", [])
        self.assertEqual((moved["owner"], moved["account"], moved["status"]), (old.id, target, "confirmed"))
        self.assertTrue(moved["operation_id"])
        self.assertEqual(set(admitted_operations), {moved["operation_id"]})
        self.assertEqual(set(peer.imports), {(moved["operation_id"], old.id)})
        self.assertEqual(moved.get("observed_profile"), moved["profile"])
        queue_move.assert_called_once()
        edit_profile.assert_called_once()
        self.assertEqual(stops, [old.current_session])
        self.assertEqual(len(fixture.world.launches), 2 if condition == "destination-exits" else 1)
        self.assertEqual(len(accepted), 1)
        destination, = destinations
        transferred = moves.read_pending_move_request(destination)
        assert isinstance(transferred, moves.PendingMoveRequest), transferred
        if condition == "newer-request":
            self.assertEqual([transferred], destination_request)
        else:
            self.assertEqual((transferred.member, transferred.request),
                             (moves.MoveMember(destination, old.name), saved))
            self.assertEqual((transferred.request.generation, transferred.request.source_account),
                             (saved.generation, saved.source_account))
        self.assertIsInstance(moves.read_latest_request(old.current_session), moves.NoLatestMoveRequest)
        published = staff.by_id(old.id)
        assert published is not None
        self.assertEqual((published.current_session, published.ownership, published.home),
                         (destination, staff.RecordedOwnership(2, target_family, remote.local_machine()),
                          staff.SessionHome(fixture.root / f".{target}")))
        delivery_ids = published.delivery_receipts if family == "claude" else published.pending_deliveries
        self.assertIn(notice, delivery_ids)
        self.assertEqual(moves.member_pin(old.id, old_group, test_member=True), note_file.NumberedAccountLabel(family, 1))
        self.assertIs(moves.read_member_move_claims(old.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertEqual(tuple(staff.by_id(job.id) for job in jobs), job_rows)
        self.assertEqual({name: fixture.world.foreground[name] for name in job_processes}, job_processes)
        group = cast(dict[str, object], json.loads(role_map.groups_file().read_text()))
        pins = cast(dict[str, object], group["test_member_pins"])
        self.assertTrue(all(job.id not in pins for job in jobs))


class NativeGroupAdmissionTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        # Each private checkout has its own trust key. This fixture forbids Git processes.
        _ = self.enterContext(patch.object(herdr, "repository_trust_key", side_effect=Path))

    @staticmethod
    def private_staff(fixture: StopMoveTests) -> staff.StaffSnapshot:
        record = cast(dict[str, object], json.loads(fixture.staff_file.read_text()))
        rows = cast(list[object], record["rows"])
        return staff.StaffSnapshot(tuple(staff.StaffRow.from_json(row) for row in rows))

    @staticmethod
    def unit(fixture: StopMoveTests, name: str, *, kind: staff.Kind | None = None) -> staff.StaffRow:
        row = replace(fixture.group_members("units").live[0].row, kind=kind or staff.admission_kind("unit", name),
                      name=name, id=staff.StaffId(fixture_runtime_id(name)),
                      current_session=staff.StaffId(fixture_runtime_id(name + "-native")),
                      worktree=staff.PresentWorktree(remote.local_machine(), fixture.home))
        snapshot = NativeGroupAdmissionTests.private_staff(fixture)
        retained = tuple(member for member in snapshot.rows if member.kind != "unit")
        return NativeGroupAdmissionTests.write_unit(fixture, retained, row)

    def another_unit(self, fixture: StopMoveTests, unit: staff.StaffRow, name: str) -> staff.StaffRow:
        checkout = fixture.home / name
        checkout.mkdir()
        row = replace(unit, kind=staff.admission_kind("unit", name), name=name, id=staff.StaffId(fixture_runtime_id(name)),
                      current_session=staff.StaffId(fixture_runtime_id(name + "-native")),
                      worktree=staff.PresentWorktree(remote.local_machine(), checkout))
        return self.write_unit(fixture, self.private_staff(fixture).rows, row)

    @staticmethod
    def write_unit(fixture: StopMoveTests, rows: tuple[staff.StaffRow, ...], row: staff.StaffRow) -> staff.StaffRow:
        parent_kind = "test_showrunner" if row.kind == "test_unit" else "showrunner"
        parent = next((member for member in rows if member.kind == parent_kind and row.reports_to(member.id)), None)
        if parent is None:
            name = "i1716-fixture-12-showrunner" if parent_kind == "test_showrunner" else "fixture"
            identity = staff.StaffId(fixture_runtime_id(name))
            parent = next((member for member in rows if member.kind == parent_kind and member.name == name), None)
            if parent is None:
                parent = staff.StaffRow(identity, parent_kind, name, staff.STAFF_ROOT, current_session=identity)
                rows = (*rows, parent)
            row = replace(row, parent=staff.ReportsTo(parent.id))
        write_text_atomic(fixture.staff_file, json.dumps({
            "schema": 2, "rows": [member.to_json() for member in (*rows, row)],
        }))
        return row

    @staticmethod
    def admit(fixture_member: staff.StaffRow, batch: str, target: str, *,
              active_owner: bool = False) -> moves.MemberMoveClaim | moves.NoAdmittedMemberMove:
        set_test_account(target)
        identity = fixture_member.current_session
        moves.write_latest_request(identity, moves.LatestMoveRequest(
            batch, "group:units", owner=moves.own_claim_owner() if active_owner else None), name=fixture_member.name)
        fence = moves.read_group_admission_fence(batch, fixture_member.id, identity, "")
        return moves.admit_group_member(fence, target)

    @contextmanager
    def native_attempts(self, home: Path, owner: staff.StaffRow, *, source: str,
                        unavailable: str = "", family: Literal["claude", "codex"] = "claude",
                        after_signal: Callable[[], None] | None = None,
                        initially_stopped: bool = False,
                        continuations: list[str] | None = None) -> Generator[list[str]]:
        identity = owner.current_session
        attempts: list[str] = []
        current = source
        stopped = initially_stopped
        process_generation = "fixture"

        def read_source(member: stop_resume.ResolvedMoveMember, observed: str, record: staff.StaffSnapshot, *,
                        check_presence: bool) -> stop_resume.LiveMoveSource | stop_resume.StoppedMoveSource:
            del member, record, check_presence
            self.assertEqual(observed, identity)
            return (stop_resume.StoppedMoveSource() if stopped else
                    stop_resume.LiveMoveSource(stop_results.ClaudeUp(identity, "w1:p1", current), 812, process_generation))

        def send_signal(pid: int, sent: signal.Signals) -> None:
            nonlocal stopped
            self.assertEqual((pid, sent), (812, signal.SIGTERM))
            stopped = True
            if after_signal is not None:
                after_signal()

        def resume(native: str, target: str, *args: object) -> stop_results.ClaudeUp | stop_results.ResumeFailed:
            del args
            nonlocal current, stopped, process_generation
            self.assertEqual(native, identity)
            self.assertTrue(stopped)
            attempts.append(target)
            if target == unavailable:
                return stop_results.ResumeFailed(native, "Fixture account cannot start.")
            current, stopped = target, False
            process_generation = f"fixture-{len(attempts)}"
            return stop_results.ClaudeUp(native, "w1:p1", target)

        def start(target: str) -> None:
            result = resume(identity, target)
            if isinstance(result, stop_results.ResumeFailed):
                raise OSError(result.reason)

        def observed_account(native: str, pane: str, *, kind: str) -> stop_results.ClaudeUp | sessions.SessionNotLive:
            self.assertEqual((native, kind), (identity, family))
            return sessions.SessionNotLive() if stopped else stop_results.ClaudeUp(identity, pane, current, pid=812)

        def process_account(pid: int) -> account.ConfiguredClaudeFolder:
            self.assertEqual(pid, 812)
            return account.ConfiguredClaudeFolder(home / ("." + current))

        def process_start(pid: int) -> str:
            self.assertEqual(pid, 812)
            return process_generation

        def liveness(native: str, **options: object) -> sessions.SessionNotLive | sessions.LiveSessionProcess:
            del options
            self.assertEqual(native, identity)
            return sessions.SessionNotLive() if stopped else sessions.LiveSessionProcess(812, started=process_generation)

        def listing() -> list[inventory.ListedSession]:
            return [inventory.ListedSession(identity, 812, "fixture", owner.name, owner.kind,
                                            home / ("." + current), "fixture", "fixture", "")]

        def conversation(*args: object, **kwargs: object) -> herdr.StoppedConversation | herdr.LiveConversation:
            del args, kwargs
            return herdr.StoppedConversation() if stopped else herdr.LiveConversation(family, (812,))

        def still_running(pid: int, started: str) -> bool:
            self.assertEqual(pid, 812)
            return not stopped and started == process_generation

        def checked_target(target: str, now: datetime, **options: object) -> accounts.MoveTargetReady:
            del now, options
            return accounts.MoveTargetReady(accounts.NamedAccount(target, home / ("." + target)))

        def native_process(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
            self.assertEqual(pid, 812)
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), process_generation, {})

        with ExitStack() as scope:
            _ = scope.enter_context(patch.object(inventory, "listing", side_effect=listing))
            _ = scope.enter_context(patch.object(accounts, "check_move_target", side_effect=checked_target))
            _ = scope.enter_context(patch.object(stop_resume, "_stop_backend", return_value=family))
            _ = scope.enter_context(patch.object(stop_resume, "_read_move_source", side_effect=read_source))
            _ = scope.enter_context(patch.object(stop_resume, "_same_process", side_effect=still_running))
            _ = scope.enter_context(patch.object(herdr, "read_conversation", side_effect=conversation))
            _ = scope.enter_context(patch.object(pane_reader, "native_process", side_effect=native_process))
            _ = scope.enter_context(patch.object(herdr, "check_native_target", return_value=True))
            _ = scope.enter_context(patch.object(stop_resume, "_signal_process", side_effect=send_signal))
            if continuations is None:
                _ = scope.enter_context(patch.object(stop_resume, "_resume_move", side_effect=resume))
            else:
                self.bind_native_launch(scope, home, owner, family, source, start, continuations)
                _ = scope.enter_context(patch.object(stop_resume, "running_on_account", side_effect=observed_account))
                _ = scope.enter_context(patch.object(stop_resume, "_resume_liveness", side_effect=liveness))
                _ = scope.enter_context(patch.object(account, "process_config_dir", side_effect=process_account))
                _ = scope.enter_context(patch.object(sessions, "process_start", side_effect=process_start))
            _ = scope.enter_context(patch.object(stop_resume, "_early_exit"))
            yield attempts

    def bind_native_launch(self, scope: ExitStack, home: Path, owner: staff.StaffRow,
                           family: Literal["claude", "codex"], source: str,
                           start: Callable[[str], None], continuations: list[str]) -> None:
        from scripts.agents import codex_trust
        from scripts.production import unit_lookup, worker
        from scripts.worktree import worktree_links

        pane = "w1:p1"
        identity = owner.current_session
        client = herdr.Herdr("fixture")
        _ = scope.enter_context(patch.object(client, "panes", return_value=[{"pane_id": pane, "workspace_id": "w1"}]))
        _ = scope.enter_context(patch.object(client, "native_session", return_value=identity))
        _ = scope.enter_context(patch.object(client, "retitle"))
        _ = scope.enter_context(patch.object(client, "producer_pane", return_value=True))

        def run_in_pane(destination: str, command: list[str]) -> None:
            self.assertEqual(destination, pane)
            account_dir, = [Path(item.split("=", 1)[1]) for item in command if item.startswith("CLAUDE_CONFIG_DIR=")]
            self.assertIn(identity, command)
            start(account_dir.name.removeprefix("."))

        def prompt(destination: str, opening: herdr.OpeningPrompt, at: datetime, timeout: int) -> herdr.PromptSubmitted:
            del timeout
            self.assertEqual(destination, pane)
            continuations.append(opening.text)
            return herdr.PromptSubmitted(at)

        def prepare(native: str, directory: str, environment: dict[str, str], removals: object
                    ) -> herdr.PreparedAgentEnvironment:
            del removals
            self.assertEqual(native, identity)
            return herdr.PreparedAgentEnvironment(Path(directory), environment)

        def launch_codex(session: str, destination: herdr.ExistingPane, environment: herdr.PreparedAgentEnvironment,
                         kind: str, arguments: list[str], opening: herdr.NoOpeningPrompt, timeout: int,
                         **options: object) -> herdr.AgentLaunched:
            del opening, timeout, options
            self.assertEqual((session, destination.pane, kind), (client.session, pane, "codex"))
            self.assertEqual(arguments[arguments.index("resume") + 1], identity)
            start(Path(environment.env["CODEX_HOME"]).name.removeprefix("."))
            return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())

        def codex_prompt(destination: str, message: str, *, target: str) -> None:
            self.assertEqual((destination, target), (pane, identity))
            continuations.append(message)

        _ = scope.enter_context(patch.object(client, "run", return_value=""))
        _ = scope.enter_context(patch.object(client, "run_in_pane", side_effect=run_in_pane))
        _ = scope.enter_context(patch.object(client, "submit_opening_prompt", side_effect=prompt))
        _ = scope.enter_context(patch.object(client, "prompt", side_effect=codex_prompt))
        label = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
        config = Path(os.environ["CONF_DIR"])
        _ = cast(object, scope.enter_context(patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"})))
        _ = write_registry(config / "models.conf")
        _ = scope.enter_context(patch.object(staff, "pending_profile_owner", return_value=()))
        settings = models_registry.LaunchSettings(family, "gpt-test" if family == "codex" else "opus", "high", "")
        _ = scope.enter_context(patch.object(models_registry, "_resolve_settings", return_value=settings))
        _ = scope.enter_context(patch.object(models_registry, "producer_launch_settings", return_value=settings))
        _ = scope.enter_context(patch.object(pane_launch, "native_kind", return_value=family))
        if family == "codex":
            for account_label in ("codex1", "codex2"):
                account_home = home / f".{account_label}"
                account_home.mkdir(exist_ok=True)
                login = f"{account_label}@example.invalid"
                write_codex_auth(account_home, login)
                _ = (home / "notes" / f"{account_label}.md").write_text(f"---\nlogin: {login}\n---\n")
        entry = pane_record.launch(pane, identity, str(home), {label: str(home / f".{source}")}, [family], kind=family)
        entry["name"] = owner.name
        pane_record.save(client.session, {pane: entry})
        _ = scope.enter_context(patch.object(herdr, "Herdr", return_value=client))
        _ = scope.enter_context(patch.object(stop_resume, "_move_launch_client", return_value=client))
        _ = scope.enter_context(patch.object(stop_resume, "_watch_resume"))
        _ = scope.enter_context(patch.object(stop_resume, "_tab_of", return_value=herdr.TabSession(pane, owner.name, "w1", identity)))
        _ = scope.enter_context(patch.object(stop_resume, "_resume_source_pane", return_value=pane_launch.ResumeSourcePane(pane)))
        _ = scope.enter_context(patch.object(stop_resume, "_finish_saved_resume"))
        _ = scope.enter_context(patch.object(stop_resume, "_check_stay", return_value=""))
        _ = scope.enter_context(patch.object(session_records, "process_start_before", return_value="fixture"))
        _ = scope.enter_context(patch.object(stop_resume, "_unit_resume_owner", return_value=unit_lookup.ProvedAbsentUnit()))
        _ = scope.enter_context(patch.object(worker, "resume_workers", return_value=stop_resume.NO_WORKERS))
        _ = scope.enter_context(patch.object(worktree_links, "place_conversation"))
        _ = scope.enter_context(patch.object(herdr, "trust_claude_launch"))
        _ = scope.enter_context(patch.object(herdr, "prepare_session_environment", side_effect=prepare))
        _ = scope.enter_context(patch.object(herdr, "launch_prepared_agent", side_effect=launch_codex))
        _ = scope.enter_context(patch.object(codex_trust, "_trusted_folders", return_value=(home,)))

    def test_hand_move_supersedes_an_admitted_group_account_that_cannot_start(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for target, active_owner in (("claude6", False), ("claude4", False), ("claude4", True)):
            with self.subTest(target=target, active_owner=active_owner), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                owner = self.unit(fixture, "i1716-gomez-4-hand-director")
                identity = owner.current_session
                source, destination = "claude6", "claude5"
                batch = "a" * 32
                self.assertIsInstance(self.admit(owner, batch, destination, active_owner=active_owner), moves.MemberMoveClaim)
                set_test_account(target)
                continuations: list[str] = []
                with (self.native_attempts(fixture.home, owner, source=source, unavailable=destination,
                                           continuations=continuations) as attempts,
                      patch.object(stop_resume, "_await_row_operation", return_value=False) as wait_for_row):
                    result = accounts.move(identity, target)
                wait_for_row.assert_not_called()
                self.assertIsInstance(result, accounts.MoveStarted, result)
                self.assertEqual(attempts, [] if target == source else [target])
                if target == source:
                    self.assertEqual(continuations, [])
                else:
                    continuation, = continuations
                    self.assertIn(f"moved from {source} to {target}", continuation)
                    self.assertIn("Continue where you stopped.", continuation)
                self.assertEqual(moves.group_admission_target(batch, identity), destination)
                self.assertIs(moves.native_group_claim(owner.id, identity), moves.NoAdmittedMemberMove.NONE)
                self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)

    def test_hand_move_restarts_work_while_the_superseded_group_still_holds_the_staff_row(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for reserve_start, remote in ((False, False), (True, False), (False, True)):
            with self.subTest(reserve_start=reserve_start, remote=remote), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                if remote:
                    set_test_account("claude4")
                    peer = fixture.home / "peer"
                    peer.mkdir()
                    env = {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}
                    _ = cast(object, scope.enter_context(patch.dict(os.environ, env)))
                    _ = scope.enter_context(patch.object(role_map, "is_role_map_host", return_value=False))

                    def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
                        del record_timeout
                        return fixture.host_command(arguments)

                    _ = scope.enter_context(patch.object(role_map, "ssh_role_map", side_effect=send))
                self.check_hand_move_restarts_work_while_group_holds_row(fixture, reserve_start=reserve_start)

    def check_hand_move_restarts_work_while_group_holds_row(self, fixture: StopMoveTests, *,
                                                          reserve_start: bool) -> None:
        owner = self.unit(fixture, "i1716-gomez-2-held-group-director")
        identity, batch = owner.current_session, "a" * 32
        source, group_account, hand_account = "claude6", "claude5", "claude4"
        claim = self.admit(owner, batch, group_account, active_owner=True)
        assert isinstance(claim, moves.MemberMoveClaim), claim
        set_test_account(hand_account)
        entered = threading.Event()
        allowed_to_release = threading.Event()

        def hold_group_row() -> None:
            with (staff.session_operation(identity, native_key=moves.native_row_key(identity)),
                  staff.mark_row_move(owner.id, group_account)):
                if reserve_start:
                    _ = moves.reserve_group_resume(owner.id, claim)
                entered.set()
                self.assertTrue(allowed_to_release.wait(10), "The hand move did not finish.")

        continuations: list[str] = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            held = pool.submit(hold_group_row)
            try:
                self.assertTrue(entered.wait(5), "The group did not take the staff row.")
                self.assertEqual(staff.row_activity(owner.id), staff.RowMoving(group_account))
                if reserve_start:
                    reserved = moves.native_group_claim(owner.id, identity)
                    assert isinstance(reserved, moves.MemberMoveClaim), reserved
                    self.assertIs(reserved.native_start, moves.NativeMoveStart.RESERVED)
                with (self.native_attempts(fixture.home, owner, source=source, continuations=continuations) as attempts,
                      patch.object(stop_resume, "_await_row_operation", return_value=False) as wait_for_row):
                    result = accounts.move(identity, hand_account)
                self.assertIsInstance(result, accounts.MoveStarted, result)
                wait_for_row.assert_not_called()
                self.assertEqual(staff.row_activity(owner.id), staff.RowMoving(group_account))
            finally:
                allowed_to_release.set()
            held.result(timeout=5)

        self.assertEqual(attempts, [hand_account])
        continuation, = continuations
        self.assertIn(f"moved from {source} to {hand_account}", continuation)
        self.assertIn("Continue where you stopped.", continuation)
        retry = moves.retained_group_retry(owner)
        assert isinstance(retry, moves.PendingMoveRequest)
        self.assertEqual((retry.request.request_id, retry.request.target), (batch, group_account))

    def test_hand_move_keeps_the_admitted_worker_group_request_for_retry(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for saved in ("retained", "newer", "torn receipt", "completed"):
            with self.subTest(saved=saved), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                self.check_hand_move_keeps_worker_group_request(fixture, saved=saved)

    def check_hand_move_keeps_worker_group_request(self, fixture: StopMoveTests, *, saved: str) -> None:
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf")
        unit = self.unit(fixture, "i1716-gomez-4-worker-parent")
        name = "i1716-gomez-4-hand-worker"
        identity = staff.native_id(fixture_runtime_id(name + "-native"))
        owner = staff.StaffRow(staff.StaffId(fixture_runtime_id(name)), "test_worker", name, staff.ReportsTo(unit.id),
                               current_session=identity, role=staff.KnownWorkerRole("impl"),
                               home=staff.SessionHome(fixture.home / ".claude6"))
        rows = (*self.private_staff(fixture).rows, owner)
        write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}))
        request = moves.MemberMoveRequest("a" * 32, "fixture-selection", "claude5")
        _ = moves.queue_member_move(owner.id, request)
        admitted = moves.admit_member_move(owner.id, request, request.revision)
        assert isinstance(admitted, moves.MemberMoveClaim)
        if saved == "completed":
            prepared = moves.record_member_move_continuation(owner.id, admitted, "Fixture already continued.")
            submitted = moves.record_member_move_submission(owner.id, prepared)
            _ = moves.mark_member_move_continued(owner.id, submitted)
        newer = moves.MemberMoveRequest("b" * 32, "new-selection", "claude3")
        if saved == "newer":
            _ = moves.queue_member_move(owner.id, newer)
        set_test_account("claude4")
        settings = models_registry.LaunchSettings("claude", "opus", "high", "")
        with (self.native_attempts(fixture.home, owner, source="claude6") as attempts,
              patch.object(models_registry, "_resolve_settings", return_value=settings)):
            result = accounts.move(identity, "claude4")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(attempts, ["claude4"])
        claims = moves.read_member_move_claims(owner.id)
        self.assertIs(claims.admitted, moves.NoAdmittedMemberMove.NONE)
        if saved == "completed":
            self.assertIs(claims.pending, moves.NoPendingMemberMove.NONE)
        else:
            self.assertEqual(claims.pending, newer if saved == "newer" else request)
        if saved == "torn receipt":
            receipt = moves.store_file().parent / "move-progress" / "admissions" / request.operation
            write_text_atomic(receipt / moves.native_row_key(owner.id), "{")
        retained = moves.retained_group_retry(owner)
        if saved in ("newer", "completed"):
            self.assertIsInstance(retained, moves.NoLatestMoveRequest)
        else:
            assert isinstance(retained, moves.PendingMoveRequest)
            self.assertEqual((retained.request.request_id, retained.request.target), (request.operation, request.account))

    def test_retry_finds_the_group_request_after_an_exit_at_the_hand_request_write(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "i1716-gomez-4-hand-write-director")
        identity, batch = owner.current_session, "a" * 32
        self.assertIsInstance(self.admit(owner, batch, "claude5"), moves.MemberMoveClaim)
        set_test_account("claude4")
        write_request = moves.write_latest_request
        hand_owner = moves.ClaimOwner(2**30, "fixture hand move")
        read_process = process_probe.process_start
        exited = False

        def process_start(pid: int, *, budget: process_probe.ProcessReadBudget = process_probe.STANDARD_PROCESS_READ_BUDGET
                          ) -> process_probe.ProcessStart:
            if pid == hand_owner.pid:
                return process_probe.Gone() if exited else process_probe.Started(hand_owner.start)
            return read_process(pid, budget=budget)

        def exit_after_hand_request(native: str, request: moves.LatestMoveRequest, *, name: str = "") -> None:
            nonlocal exited
            write_request(native, request, name=name)
            if native == identity and request.target == "claude4":
                self.assertEqual(request.owner, hand_owner)
                exited = True
                raise SystemExit("Fixture exited after the hand request write.")

        with (self.native_attempts(fixture.home, owner, source="claude6") as attempts,
              patch.object(process_probe, "process_start", side_effect=process_start)):
            with (patch.object(stop_resume, "_own_claim_owner", return_value=hand_owner),
                  patch.object(moves, "write_latest_request", side_effect=exit_after_hand_request),
                  self.assertRaisesRegex(SystemExit, "Fixture exited after the hand request write.")):
                _ = accounts.move(identity, "claude4")
            set_test_account("claude5")
            with (patch.object(stop_resume, "_await_row_operation", return_value=False) as wait_for_row,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(["retry", batch, identity]), 0, output.getvalue() + errors.getvalue())
            wait_for_row.assert_not_called()
        self.assertEqual(attempts, ["claude5"])

    def test_group_move_to_the_current_account_preserves_the_test_route(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for earlier_live_batch in (False, True):
            with self.subTest(earlier_live_batch=earlier_live_batch), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                self.check_same_account_move_with_test_pin(fixture, earlier_live_batch=earlier_live_batch)

    def check_same_account_move_with_test_pin(self, fixture: StopMoveTests, *, earlier_live_batch: bool) -> None:
        selection, earlier_batch = "a" * 32, "b" * 32
        owner = self.unit(fixture, "director")
        test_owner = self.another_unit(fixture, owner, "i1716-gomez-4-pinned-director")
        source, destination = "claude6", "claude5"
        _ = accounts.set_group_account("units", destination, why="Fixture group selection.", move_id=selection)
        set_test_account(source)
        _ = moves.pin_member(test_owner.id, "units", source, test_member=True)
        self.assertEqual(member_account.resume_account("claude", test_owner).label, source)
        set_test_account("claude4")
        intent = moves.SelectedGroupMove("units", selection, earlier_batch)
        if earlier_live_batch:
            director = self.another_unit(fixture, owner, "earlier-director")
            moves.write_latest_request(director.current_session, moves.LatestMoveRequest(earlier_batch, "group:units"),
                                       name=director.name)
            with accounts.group_member_admission(intent, earlier_batch):
                self.assertTrue(moves.save_group_member_admission(earlier_batch, director.id,
                                                                  director.current_session, destination))
        live = accounts.LiveGroupMember(owner.current_session, owner.name, "units", fixture.home / f".{source}")
        members = accounts.GroupMoveMembers((accounts.LiveStaffMoveMember(owner, live),), (), False,
                                            frozenset((owner.current_session,)))
        with (self.native_attempts(fixture.home, owner, source=source) as attempts,
              patch.object(accounts, "group_move_members", return_value=members),
              patch.object(accounts, "_start_test_group_pin_cleanup", return_value="") as cleanup):
            result = accounts.move_group("units", destination)
        self.assertIsInstance(result, accounts.GroupMoveStarted, result)
        self.assertEqual(attempts, [destination])
        cleanup.assert_not_called()
        self.assertIn(test_owner.id, moves.test_pin_members())
        self.assertEqual(member_account.resume_account("claude", test_owner).label, "claude4")
        if earlier_live_batch:
            with accounts.group_member_admission(intent, earlier_batch):
                self.assertEqual(moves.completion_selection_id(role_map.read_role_map(fresh=True).groups, "units"),
                                 selection)

    def test_group_move_reaches_its_live_member_when_test_pin_transport_fails(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "director")
        test_director = self.another_unit(fixture, owner, "i1716-gomez-4-offline-director")
        source, destination = "claude6", "claude5"
        selection = "a" * 32
        _ = accounts.set_group_account("units", destination, why="Fixture group selection.", move_id=selection)
        set_test_account(source)
        _ = moves.pin_member(test_director.id, "units", source, test_member=True)
        live = accounts.LiveGroupMember(owner.current_session, owner.name, "units", fixture.home / f".{source}")
        observed = accounts.LocalRoleSessions({}, {"units": [live]}, (), (), (), False,
                                              frozenset((owner.current_session,)))
        peer = fixture.home / "peer"
        peer.mkdir()
        failed_requests: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...]) -> str:
            if (arguments[:3] == ("member-pins-current", "units", "test-role")
                    or arguments[:4] == ("member-pin-write", "test-role", "units", "expire-stale")):
                failed_requests.append(arguments)
                raise OSError("Fixture test pin transport failed.")
            return fixture.host_command(arguments)

        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              patch.object(accounts, "_read_local_role_sessions", return_value=observed),
              patch.object(accounts, "_start_test_group_pin_cleanup", return_value="") as cleanup,
              self.native_attempts(fixture.home, owner, source=source) as attempts):
            result = accounts.move_group("units", destination)
            self.assertIsInstance(result, accounts.GroupMoveStarted, result)
            self.assertEqual(failed_requests, [])
            cleanup.assert_not_called()
        self.assertEqual(attempts, [destination])
        self.assertEqual(failed_requests, [])
        self.assertEqual(member_account.resume_account("claude", test_director).label, source)

    def test_group_move_keeps_live_output_when_test_pin_cleanup_starts(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        with ExitStack() as stack:
            fixture = set_up_fixture(stack.callback, StopMoveTests())
            live_only = self.move_live_group_with_cleanup(fixture, include_test=False)
        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        self.assertEqual(self.move_live_group_with_cleanup(fixture, include_test=True), live_only)

    def move_live_group_with_cleanup(self, fixture: StopMoveTests, *, include_test: bool) -> tuple[int, str, str]:
        owner = self.unit(fixture, "director")
        test_member = self.another_unit(fixture, owner, "i1716-gomez-8-cleanup-director")
        source, target = "claude6", "claude5"
        live = accounts.LiveGroupMember(owner.current_session, owner.name, "units", fixture.home / f".{source}")
        members = accounts.GroupMoveMembers((accounts.LiveStaffMoveMember(owner, live),), (), False,
            frozenset((owner.current_session,)), inactive=(test_member,) if include_test else ())
        real_popen = subprocess.Popen

        def start(command: list[str], *args: object, **kwargs: object) -> object:
            if "expire-test-group-pins" in command:
                self.assertIn(test_member.id, command)
                return Mock(wait=Mock(return_value=0))
            return cast(Callable[..., object], real_popen)(command, *args, **kwargs)

        with (patch.object(accounts, "group_move_members", return_value=members),
              patch.object(subprocess, "Popen", side_effect=start),
              self.native_attempts(fixture.home, owner, source=source) as attempts):
            result = accounts.move_group("units", target)
        assert isinstance(result, accounts.GroupMoveStarted), result
        self.assertEqual(attempts, [target])
        self.assertFalse((moves.store_file().parent / "test-pin-expiry").exists())
        return (result.returncode, re.sub(r" \([\d.]+ s\)", "", result.stdout), result.stderr)

    def test_live_hand_move_keeps_the_pin_exception_boundary(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "director")
        with (self.native_attempts(fixture.home, owner, source="claude6") as attempts,
              patch.object(moves, "pin_member", side_effect=staff.StaffRefused("Fixture pin authority refused.")),
              self.assertRaisesRegex(staff.StaffRefused, "Fixture pin authority refused")):
            _ = accounts.move(owner.current_session, "claude5")
        self.assertEqual(attempts, [])

    def test_expire_test_group_pins_command_preserves_the_live_pin(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        live = self.unit(fixture, "director")
        test_director = self.another_unit(fixture, live, "i1716-gomez-7-pinned-director")
        selection, source, target = "a" * 32, "claude6", "claude5"
        _ = accounts.set_group_account("units", target, why="Fixture group selection.", move_id=selection)
        _ = moves.pin_member(live.id, "units", source, test_member=False)
        set_test_account(source)
        _ = moves.pin_member(test_director.id, "units", source, test_member=True)
        for request in ("b" * 32, selection):
            with self.subTest(selection=request):
                self.assertEqual(accounts.main(["expire-test-group-pins", "units", request,
                                                live.id, test_director.id]), 0)
                self.assertEqual(member_account.resume_account("claude", test_director).label, source)
                self.assertEqual(moves.member_pin(live.id, "units", test_member=False),
                                 note_file.NumberedAccountLabel("claude", 6))

    def test_delayed_test_pin_cleanup_can_retry_without_erasing_a_later_hand_pin(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        old = self.unit(fixture, "i1716-gomez-2-older-pin")
        hand = self.another_unit(fixture, old, "i1716-gomez-2-later-pin")
        at = datetime.now(timezone.utc).isoformat()
        selection, target = "b" * 32, "claude5"
        role_map.write_role_map(role_map.RoleMapChange("units", target, "Fixture group selection.", at, selection))
        set_test_account("claude6")
        for member in (old, hand):
            _ = moves.pin_member(member.id, "units", "claude6", test_member=True)
        cutoff = time.time_ns()
        set_test_account("claude4")
        _ = moves.pin_member(hand.id, "units", "claude4", test_member=True)
        path = role_map.groups_file()
        before = path.read_bytes()
        arguments = ["expire-test-group-pins", "units", selection, "--stale", "--before", str(cutoff), old.id, hand.id]

        with (file_lock.exclusive(path.with_suffix(".lock")),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(accounts.main(arguments), 1)
        self.assertIn("test pin cleanup pending", errors.getvalue() + output.getvalue())
        self.assertEqual(path.read_bytes(), before)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(accounts.main(arguments), 0)
        self.assertIn("Test pin cleanup complete.", output.getvalue())
        document = cast(dict[str, object], json.loads(path.read_text()))
        pins = cast(dict[str, object], document["test_member_pins"])
        self.assertEqual(set(pins), {hand.id})
        self.assertEqual(member_account.resume_account("claude", old).label, "claude4")
        self.assertEqual(member_account.resume_account("claude", hand).label, "claude4")

    def test_hand_move_reaches_its_target_when_the_group_admission_receipt_is_corrupt(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "i1716-gomez-4-receipt-director")
        batch = "a" * 32
        self.assertIsInstance(self.admit(owner, batch, "claude5"), moves.MemberMoveClaim)
        set_test_account("claude4")
        receipt = moves.store_file().parent / "move-progress" / "admissions" / batch / moves.native_row_key(owner.id)
        corrupt = '{"target": 5}'
        _ = receipt.write_text(corrupt)
        with self.native_attempts(fixture.home, owner, source="claude6") as attempts:
            result = accounts.move(owner.current_session, "claude4")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(attempts, ["claude4"])
        self.assertEqual(receipt.read_text(), corrupt)
        self.assertIs(moves.native_group_claim(owner.id, owner.current_session), moves.NoAdmittedMemberMove.NONE)

    def test_live_hand_move_ignores_a_corrupt_claim(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "director")
        path = moves.store_file().parent / "member-move-claims" / moves.native_row_key(owner.id)
        path.parent.mkdir(parents=True)
        corrupt = b'{"generation": "invalid"}'
        _ = path.write_bytes(corrupt)
        with self.native_attempts(fixture.home, owner, source="claude6") as attempts:
            result = accounts.move(owner.current_session, "claude5")
            self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(attempts, ["claude5"])
        self.assertIs(moves.read_member_move_claims(owner.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_result_and_retry_report_other_members_when_a_test_claim_is_corrupt(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for command in ("result", "retry"):
            with self.subTest(command=command), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                live = self.unit(fixture, "director")
                corrupt = self.another_unit(fixture, live, "i1716-gomez-4-corrupt-director")
                healthy = self.another_unit(fixture, live, "i1716-gomez-4-healthy-director")
                write_text_atomic(moves.latest_request_path(live.current_session), json.dumps({
                    "request_id": "a" * 32, "target": "claude4", "name": live.name, "native_session": live.current_session,
                }))
                batch = "b" * 32
                self.assertIsInstance(self.admit(healthy, batch, "claude5"), moves.MemberMoveClaim)
                _ = moves.supersede_group_member_move(healthy.id, healthy.current_session)
                moves.remove_latest_request(healthy.current_session, batch)
                path = moves.store_file().parent / "member-move-claims" / moves.native_row_key(corrupt.id)
                write_text_atomic(path, '{"generation": "invalid"}')
                launches: list[tuple[str, str]] = []

                def resume(native: str, target: str, *arguments: object) -> stop_results.ClaudeUp:
                    del arguments
                    launches.append((native, target))
                    return stop_results.ClaudeUp(native, "w1:p1", target)

                with (patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(stop_resume, "_resume_move", side_effect=resume),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    code = stop_resume.main([command])
                self.assertEqual(code, 0, errors.getvalue())
                if command == "result":
                    for row, target in ((live, "claude4"), (healthy, "claude5")):
                        self.assertIn(f"{row.name}: {target}", output.getvalue())
                else:
                    self.assertCountEqual(launches, [(live.current_session, "claude4"), (healthy.current_session, "claude5")])
                self.assertEqual(path.read_text(), '{"generation": "invalid"}')

    def test_live_native_moves_claim_group_and_hand_requests(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "director")
        identity = owner.current_session
        batch = "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Fixture group move.", move_id=batch)
        peer = fixture.home / "peer"
        peer.mkdir()
        commands: list[tuple[str, ...]] = []
        continuations: list[str] = []

        def send(arguments: tuple[str, ...]) -> str:
            commands.append(arguments)
            return fixture.host_command(arguments)

        def check_signal() -> None:
            self.assertIsInstance(moves.native_group_claim(owner.id, identity), moves.MemberMoveClaim)

        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              record_move_files() as trace,
              self.native_attempts(fixture.home, owner, source="claude6", after_signal=check_signal,
                                   continuations=continuations) as attempts):
            group_result, = stop_resume.move_sessions([identity], "claude5", why="Fixture group move.",
                                                       intent=moves.SelectedGroupMove("units", batch, batch))
            self.assertIsInstance(group_result, stop_results.ClaudeUp, group_result)
            group_continuation, = continuations
            continuations.clear()
            hand_result = accounts.move(identity, "claude4")
        self.assertIsInstance(hand_result, accounts.MoveStarted, hand_result)
        self.assertEqual(attempts, ["claude5", "claude4"])
        self.assertIn("moved from claude6 to claude5", group_continuation)
        hand_continuation, = continuations
        self.assertIn("moved from claude5 to claude4", hand_continuation)
        self.assertIn("Continue where you stopped.", hand_continuation)
        with self.subTest(evidence="commands"):
            hand = trace.requests[1]["request_id"]
            self.assertEqual([command[:4] for command in commands], [
                ("group-move-register", "units", batch, batch),
                ("group-move-check", "units", batch, batch),
                ("member-pin-read", owner.id, "units", "test-role"),
                ("member-pin-write", owner.id, "units", "claude5"),
                ("member-move-claim", "finish", owner.id, batch),
                ("group-move-close", "units", batch, batch),
                ("member-pin-read", owner.id, "units", "test-role"),
                ("member-pin-write", owner.id, "units", "claude4"),
                ("member-pin-write", owner.id, "units", "claude4"),
                ("member-move-claim", "finish", owner.id, hand),
            ])
            for index, operation in ((2, batch), (6, hand)):
                self.assertEqual(commands[index][4], "revision")
                self.assertEqual(commands[index + 1][4:7], ("test-role", "admit", operation))
                self.assertEqual(commands[index + 1][-1], identity)
        for command in (command for command in commands if command[0] in ("group-move-register", "group-move-close")):
            payload = cast(dict[str, object], json.loads(command[4]))
            self.assertEqual((payload["group"], payload["target"]), ("units", "claude5"))
        with self.subTest(evidence="staff reads"):
            self.assertEqual([caller for kind, caller in trace.staff_reads if kind == "local"],
                             ["move_member", "move_member", "configured_launch", "move_member", "pane_move_worker",
                              "move_member", "move_member", "move_member", "configured_launch", "move_member"])
            self.assertEqual(sum(kind == "initial" for kind, _ in trace.staff_reads), 25, trace.staff_reads)
        with self.subTest(evidence="latest requests"):
            group_request, hand_request = trace.requests
            for saved in trace.requests:
                generation = saved.pop("generation")
                assert isinstance(generation, str)
                self.assertRegex(generation, r"[a-f0-9]{32}\Z")
            self.assertEqual(group_request, {"request_id": batch, "target": "group:units",
                                            "name": "fixture/director", "native_session": identity})
            hand_id = hand_request["request_id"]
            assert isinstance(hand_id, str)
            self.assertRegex(hand_id, r"[0-9a-f]{32}\Z")
            self.assertNotEqual(hand_id, batch)
            claim_owner = moves.own_claim_owner()
            self.assertEqual(hand_request, {"request_id": hand_id, "target": "claude4", "name": "fixture/director",
                                           "native_session": identity, "pid": claim_owner.pid, "start": claim_owner.start})
        with self.subTest(evidence="group pin"):
            document, = trace.group_writes
            pin = {"group": "units", "selection": document["units"], "label": "claude4"}
            self.assertEqual(document["member_pins"], {owner.id: {**pin, "families": {"claude": pin}}})

    def test_a_test_role_hand_move_refuses_a_missing_route_on_an_old_authority(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "i1716-gomez-6-old-authority-director")
        _ = accounts.set_group_account("units", "claude5", why="Fixture selection.")
        source, target = "claude6", "claude4"
        commands: list[tuple[str, ...]] = []

        def old_authority(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            commands.append(arguments)
            with old_pin_authority(arguments):
                return fixture.host_command(arguments)

        peer = fixture.home / "peer"
        peer.mkdir()
        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=old_authority), record_move_files() as trace,
              self.native_attempts(fixture.home, owner, source=source) as attempts):
            result = accounts.move(owner.current_session, target)
        self.assertEqual(result, accounts.MoveRefused("missing claude test account"))
        self.assertEqual(attempts, [])
        self.assertEqual(commands, [("role-map-read",)])
        self.assertEqual(trace.group_writes, [])

    def test_second_units_batch_uses_the_new_account_after_resume_pending(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "pending-director")
        source, blocked, target = "claude6", "claude5", "claude4"
        identity = owner.current_session
        session = accounts.LiveGroupMember(identity, owner.name, "units", fixture.home / f".{source}")
        live = accounts.GroupMoveMembers((accounts.LiveStaffMoveMember(owner, session),), (), False, frozenset((identity,)))
        stopped = accounts.GroupMoveMembers((), (owner,), False, frozenset())
        with (self.native_attempts(fixture.home, owner, source=source, unavailable=blocked) as attempts,
              patch.object(accounts, "group_move_members", side_effect=[live, stopped]),
              patch.object(accounts, "_start_test_group_pin_cleanup", return_value="", create=True)):
            first = accounts.move_group("units", blocked)
            assert isinstance(first, accounts.GroupMoveStartFailed), first
            outcome, = first.outcomes
            self.assertIsInstance(outcome, stop_results.ResumePending)
            with record_move_files() as result_trace, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(stop_resume.main(["result"]), 0)
            self.assertEqual(output.getvalue(), f"fixture/{owner.name}: group:units\n")
            second = accounts.move_group("units", target)
        self.assertIsInstance(second, accounts.GroupMoveStarted, second)
        self.assertEqual(attempts, [blocked, target])
        self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
        self.assertEqual([caller for kind, caller in result_trace.staff_reads if kind == "initial"],
                         ["session_operation", "session_operation"])

    def test_second_producer_batch_uses_the_new_pool_after_resume_pending(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        name = "i1716-gomez-4-pending-producer"
        identity = staff.native_id(fixture_runtime_id(name))
        owner = staff.StaffRow(identity, staff.admission_kind("producer", name), name, staff.STAFF_ROOT,
                               current_session=identity, home=staff.SessionHome(fixture.home / ".codex1"))
        write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [owner.to_json()]}))
        with (self.native_attempts(fixture.home, owner, source="codex1", unavailable="codex2",
                                   family="codex") as attempts,
              patch.object(stop_resume, "_group_excludes_test_members", return_value=False),
              patch.object(accounts, "eligible_producers", return_value=(owner,))):
            for target in ("codex2", "codex3"):
                role_map.write_role_map(role_map.RoleMapChange("workers", target, "Fixture pool.",
                                                             datetime.now(timezone.utc).isoformat()))
                set_test_account(target)
                result = accounts.move_workers(target, follow_role=True)
                if target == "codex2":
                    assert isinstance(result, accounts.GroupMoveStartFailed), result
                    outcome, = result.outcomes
                    self.assertIsInstance(outcome, stop_results.ResumePending)
                    claim = moves.native_group_claim(owner.id, identity)
                    assert isinstance(claim, moves.MemberMoveClaim)
                    self.assertEqual(claim.request.account, target)
                else:
                    self.assertIsInstance(result, accounts.GroupMoveStarted, result)
            self.assertEqual(attempts, ["codex2", "codex3"])
        self.assertIs(moves.native_group_claim(owner.id, identity), moves.NoAdmittedMemberMove.NONE)

    def test_peer_clear_and_retry_recover_the_producer_claim_by_original_operation(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        name = "i1716-gomez-2-peer-clear-producer"
        identity = staff.native_id(fixture_runtime_id(name))
        owner = staff.StaffRow(identity, staff.admission_kind("producer", name), name, staff.STAFF_ROOT, current_session=identity,
                               home=staff.SessionHome(fixture.home / ".codex1"))
        write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [owner.to_json()]}))
        batch, source, target = "a" * 32, "codex1", "codex2"
        set_test_account(target)
        at = datetime.now(timezone.utc)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex4", "Fixture pool.", at.isoformat()))
        revision = moves.member_move_revision("workers", member=owner.id, target=target, test_member=True)
        request = moves.MemberMoveRequest(batch, revision, target, moves.NativeGroupMove(owner.id, identity))
        generation = moves.admit_authority_member_move(owner.id, moves.AccountSelectionAdmission("workers", test_member=True), request, source)
        self.assertGreater(generation, 0)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture changed pool.", at.isoformat()))
        peer = fixture.home / "peer"
        peer.mkdir()
        reads: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[:2] == ("member-move-claim", "read"):
                self.assertEqual(arguments, ("member-move-claim", "read", owner.id, batch))
                lock = moves.store_file().parent / "move-progress" / ".lock"
                with file_lock.exclusive(lock, wait=False) as acquired:
                    self.assertIs(acquired, file_lock.LockResult.ACQUIRED)
                self.assertIsInstance(staff.row_activity(owner.id), staff.RowAvailable)
                self.assertIsInstance(staff.row_activity(moves.native_row_key(identity)), staff.RowAvailable)
                reads.append(arguments)
            return fixture.host_command(arguments)

        failure = moves.MemberMoveFailed(at, timedelta(), "Fixture resume pending.", target, stopped=True)
        member = moves.MoveMemberProgress(moves.MoveMember(owner.id, name), failure, moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "producers", target, "", moves.MoveInitiator.HAND, at, (member,))
        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              self.native_attempts(fixture.home, owner, source=source, family="codex", initially_stopped=True) as attempts):
            moves.write_latest_request(identity, moves.LatestMoveRequest(batch, target, explicit_group_scope=True),
                                       name=name)
            moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
            self.assertEqual(moves.clear_moves(batch), 1)
            self.assertEqual(reads, [("member-move-claim", "read", owner.id, batch)])
            retained = moves.read_latest_request(identity)
            assert isinstance(retained, moves.LatestMoveRequest)
            self.assertEqual((retained.request_id, retained.target), (batch, target))
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(stop_resume.main(["retry", batch, identity]), 0, errors.getvalue())
            self.assertIn("The retry resumes the original move request.", output.getvalue())
            self.assertGreater(len(reads), 1)
            self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
        self.assertEqual(attempts, [target])
        self.assertIsNone(moves.read_authority_group_claim(owner.id, batch))

    def test_live_producer_claims_the_workers_request(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        identity = staff.native_id(fixture_runtime_id("live-producer-control"))
        owner = staff.StaffRow(identity, "producer", "producer", staff.STAFF_ROOT,
                               current_session=identity, home=staff.SessionHome(fixture.home / ".codex1"))
        write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [owner.to_json()]}))
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.",
                                                     datetime.now(timezone.utc).isoformat()))
        revision = moves.member_move_revision("workers", member=owner.id, test_member=False)
        calls: list[tuple[str, ...]] = []
        continuations: list[str] = []

        def send(arguments: tuple[str, ...]) -> str:
            calls.append(arguments)
            return fixture.host_command(arguments)

        peer = fixture.home / "peer"
        peer.mkdir()
        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              patch.object(accounts, "eligible_producers", return_value=(owner,)),
              record_move_files() as trace,
              self.native_attempts(fixture.home, owner, source="codex1", family="codex",
                                   continuations=continuations) as attempts):
            result = accounts.move_workers("codex2", follow_role=True)
        self.assertIsInstance(result, accounts.GroupMoveStarted, result)
        self.assertEqual(attempts, ["codex2"])
        continuation, = continuations
        self.assertIn("moved from codex1 to codex2", continuation)
        with self.subTest(evidence="commands"):
            operation = trace.requests[0]["request_id"]
            self.assertEqual(calls, [
                ("role-map-read",), ("role-map-read",),
                ("member-pin-read", owner.id, "workers", "test-role", "revision"),
                ("member-pin-write", owner.id, "workers", "codex2", "test-role", "admit", operation, revision, "codex1", identity),
                ("member-move-claim", "finish", owner.id, operation, "1"),
                ("role-map-read",),
            ])
        with self.subTest(evidence="staff reads"):
            self.assertEqual(trace.staff_reads, [
                ("initial", "_record_home"), ("local", "_run_worker_moves"), ("initial", "move_sessions"),
                ("initial", "_lock_move_row"), ("initial", "session_operation"), ("initial", "session_operation"),
                ("initial", "_run_move_pass"), ("initial", "read"), ("local", "move_member"), ("local", "move_member"),
                ("initial", "session_operation"), ("initial", "session_operation"), ("initial", "_stop"), ("initial", "read"),
                ("local", "configured_launch"), ("local", "move_member"), ("local", "_run_worker_moves"),
            ])
        with self.subTest(evidence="latest requests"):
            request, = trace.requests
            generation = request.pop("generation")
            assert isinstance(generation, str)
            self.assertRegex(generation, r"[a-f0-9]{32}\Z")
            request_id = request["request_id"]
            assert isinstance(request_id, str)
            self.assertRegex(request_id, r"[0-9a-f]{32}\Z")
            self.assertEqual(request, {"request_id": request_id, "target": "codex2", "name": owner.name,
                                       "native_session": identity, "explicit_group_scope": True})

    def test_retry_resumes_on_the_admitted_group_target_and_finishes_the_admission(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        for stopped in (False, True):
            with self.subTest(stopped=stopped), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                owner = self.unit(fixture, "test-group-retry-director", kind="test_unit")
                identity = owner.current_session
                batch, later = "a" * 32, "b" * 32
                self.assertIsInstance(self.admit(owner, batch, "claude5"), moves.MemberMoveClaim)
                with self.native_attempts(fixture.home, owner, source="claude5", initially_stopped=stopped) as attempts:
                    self.assertEqual(stop_resume.main(["retry", batch, identity]), 0)
                self.assertEqual(attempts, ["claude5"] if stopped else [])
                self.assertIs(moves.native_group_claim(owner.id, identity), moves.NoAdmittedMemberMove.NONE)
                self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
                self.assertIsInstance(self.admit(owner, later, "claude4"), moves.MemberMoveClaim)

    def test_retry_after_a_hand_move_launches_on_the_saved_group_target(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "test-hand-retry-director", kind="test_unit")
        identity = owner.current_session
        batch = "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Fixture group selection.", move_id=batch)
        self.assertIsInstance(self.admit(owner, batch, "claude5"), moves.MemberMoveClaim)
        set_test_account("claude4")
        continuations: list[str] = []
        with self.native_attempts(fixture.home, owner, source="claude6", continuations=continuations) as attempts:
            hand = accounts.move(identity, "claude4")
            self.assertIsInstance(hand, accounts.MoveStarted, hand)
            hand_continuation, = continuations
            self.assertIn("moved from claude6 to claude4", hand_continuation)
            self.assertIn("Continue where you stopped.", hand_continuation)
            retained = moves.retained_group_retry(owner)
            assert isinstance(retained, moves.PendingMoveRequest)
            self.assertEqual((retained.request.request_id, retained.request.target), (batch, "claude5"))
            set_test_account("claude5")
            self.assertEqual(stop_resume.main(["retry", batch, identity]), 0)
        self.assertEqual(attempts, ["claude4", "claude5"])
        self.assertIsInstance(moves.retained_group_retry(owner), moves.NoLatestMoveRequest)

    def test_remote_group_checks_without_native_or_staff_row_locks(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        owner = self.unit(fixture, "i1716-gomez-4-remote-director")
        identity, batch = owner.current_session, "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Fixture selection.", move_id=batch)
        set_test_account("claude5")
        checked: list[str] = []
        mac = fixture.home / "fixture-mac"

        def check(arguments: tuple[str, ...], *, machine: str = role_map.ROLE_MAP_HOST, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[0] == "group-move-check":
                self.assertIsInstance(staff.row_activity(moves.native_row_key(identity)), staff.RowAvailable)
                self.assertIsInstance(staff.row_activity(owner.id), staff.RowAvailable)
                prior = moves.read_latest_request(identity)
                assert isinstance(prior, moves.LatestMoveRequest)
                moves.write_latest_request(identity, replace(prior, request_id="b" * 32),
                                           name=owner.name)
                moves.write_latest_request(identity, prior, name=owner.name)
                checked.append(prior.request_id)
                return ""
            return fixture.host_command(arguments, machine=machine)

        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=check),
              patch.object(stop_resume, "_group_excludes_test_members", return_value=False),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_resume_move") as resume):
            result, = stop_resume.move_sessions([identity], "claude5", why="Fixture remote move.",
                                                intent=moves.SelectedGroupMove("units", batch, batch))
        self.assertEqual(checked, [batch])
        assert isinstance(result, stop_results.StopFailed)
        self.assertIn("no longer owns this request", result.reason)
        resume.assert_not_called()

    def test_scheduled_group_move_excludes_test_staff_ids(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        fixture = set_up_fixture(self.addCleanup, StopMoveTests())
        live = self.unit(fixture, "director")
        test_director = self.another_unit(fixture, live, "i1716-gomez-7-slow-director")
        batch, source, destination = "a" * 32, "claude6", "claude5"
        _ = accounts.set_group_account("units", destination, why="Fixture group selection.", move_id=batch)
        pids: dict[str, int] = {live.current_session: 812, test_director.current_session: 813}
        native_ids = {pid: identity for identity, pid in pids.items()}
        stopped: set[int] = set()
        resumed: list[str] = []

        def read_source(member: stop_resume.ResolvedMoveMember, identity: str, record: staff.StaffSnapshot, *,
                        check_presence: bool) -> stop_resume.LiveMoveSource:
            del member, record, check_presence
            return stop_resume.LiveMoveSource(stop_results.ClaudeUp(identity, "w1:p1", source), pids[identity], "fixture")

        def conversation(identity: str, kind: Literal["claude", "codex"]) -> herdr.LiveConversation:
            return herdr.LiveConversation(kind, (pids[identity],))

        def native_process(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            self.assertEqual(kind, "claude")
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(native_ids[pid]), "fixture", {})

        def send_signal(pid: int, number: int) -> None:
            self.assertEqual(number, signal.SIGTERM)
            stopped.add(pid)

        def still_running(pid: int, started: str) -> bool:
            self.assertEqual(started, "fixture")
            return pid not in stopped

        def resume(identity: str, target: str, *arguments: object) -> stop_results.ClaudeUp:
            del arguments
            self.assertIn(pids[identity], stopped)
            resumed.append(identity)
            return stop_results.ClaudeUp(identity, "w1:p1", target)

        selected = (test_director.id, live.id)
        listed = [inventory.ListedSession(row.current_session, pids[row.current_session], "fixture", row.name, row.kind,
                                         fixture.home / f".{source}", "fixture", "fixture", "")
                  for row in (live, test_director)]
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(moves, "test_member_account", wraps=moves.test_member_account) as check_test_account,
              patch.object(inventory, "listing", return_value=listed),
              patch.object(stop_resume, "_read_move_source", side_effect=read_source),
              patch.object(stop_resume, "_signal_process", side_effect=send_signal),
              patch.object(stop_resume, "_same_process", side_effect=still_running),
              patch.object(stop_resume, "_resume_move", side_effect=resume),
              patch.object(stop_resume, "_early_exit"),
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(pane_reader, "native_process", side_effect=native_process),
              patch.object(herdr, "check_native_target", return_value=True)):
            outcomes = stop_resume.move_sessions([str(identity) for identity in selected], destination,
                                                why="Fixture group move.", cause="auto",
                                                staff_members=selected,
                                                intent=moves.SelectedGroupMove("units", batch, batch))

        self.assertEqual(outcomes, [stop_results.ClaudeUp(live.current_session, "w1:p1", destination)])
        self.assertEqual(resumed, [live.current_session])
        self.assertEqual(stopped, {pids[live.current_session]})
        check_test_account.assert_not_called()
        self.assertEqual({member.member.reference for member in moves.read_tracked_move(batch).progress.members}, {live.id})

    def test_codex_group_admits_a_producer_before_the_stop(self) -> None:
        from scripts.accounts.test_stop_move import StopMoveTests

        cases: tuple[Literal["selected", "stale", "live stale", "after preflight", "blocked", "blocked retry",
                             "clear retry"], ...] = (
            "selected", "stale", "live stale", "after preflight", "blocked", "blocked retry", "clear retry")
        for case in cases:
            with self.subTest(pool=case), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, StopMoveTests())
                name = f"i1716-gomez-4-codex-producer-{case.replace(' ', '-')}"
                identity = staff.native_id(fixture_runtime_id(name))
                if case == "live stale":
                    name = "live-producer"
                owner = staff.StaffRow(identity, staff.admission_kind("producer", name), name, staff.STAFF_ROOT,
                                       current_session=identity, home=staff.SessionHome(fixture.home / ".codex1"))
                write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [owner.to_json()]}))
                resumed = self.exercise_producer_move(fixture.home, owner, "codex1", "codex2", pool=case)
                self.assertEqual(resumed, ["codex2"] if case in ("selected", "live stale", "blocked retry", "clear retry") else [])
                if case != "blocked":
                    self.assertIs(moves.native_group_claim(owner.id, identity), moves.NoAdmittedMemberMove.NONE)

    def exercise_producer_move(self, home: Path, owner: staff.StaffRow, source: str, destination: str, *,
                               pool: Literal["selected", "stale", "live stale", "after preflight", "blocked",
                                             "blocked retry", "clear retry"]
                               ) -> list[str]:
        current = source
        stopped = False
        identity = owner.current_session
        original: moves.LatestMoveRequest | moves.NoLatestMoveRequest = moves.NoLatestMoveRequest()
        fail_start = pool in ("blocked", "blocked retry", "clear retry")
        # Simulate the native process and check the stored claim before a signal.
        def read_source(member: stop_resume.ResolvedMoveMember, observed: str, record: staff.StaffSnapshot, *,
                        check_presence: bool) -> stop_resume.LiveMoveSource | stop_resume.StoppedMoveSource:
            del member, record, check_presence
            self.assertEqual(observed, identity)
            if stopped:
                return stop_resume.StoppedMoveSource()
            return stop_resume.LiveMoveSource(stop_results.ClaudeUp(identity, "w1:p1", current), 812, "fixture")

        def send_signal(pid: int, sent: signal.Signals) -> None:
            nonlocal stopped
            self.assertNotIn(pool, ("stale", "after preflight"))
            self.assertEqual((pid, sent), (812, signal.SIGTERM))
            claim = moves.native_group_claim(owner.id, identity)
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertEqual(claim.request.account, destination)
            stopped = True

        def still_running(pid: int, start: str) -> bool:
            self.assertEqual((pid, start), (812, "fixture"))
            return not stopped

        resumed: list[str] = []

        def resume(native: str, account: str, *arguments: object) -> stop_results.ClaudeUp | stop_results.ResumeFailed:
            nonlocal current, stopped, fail_start
            del arguments
            self.assertEqual(native, identity)
            self.assertTrue(stopped)
            saved = moves.read_latest_request(identity)
            assert isinstance(saved, moves.LatestMoveRequest)
            if isinstance(original, moves.LatestMoveRequest):
                self.assertEqual((saved.request_id, saved.generation), (original.request_id, original.generation))
            if fail_start:
                fail_start = False
                self.assertEqual(account, destination)
                return stop_results.ResumeFailed(native, "Fixture start is pending.")
            current, stopped = account, False
            resumed.append(account)
            return stop_results.ClaudeUp(native, "w1:p1", account)

        family = "codex"

        def conversation(*args: object, **kwargs: object) -> herdr.StoppedConversation | herdr.LiveConversation:
            del args, kwargs
            return herdr.StoppedConversation() if stopped else herdr.LiveConversation(family, (812,))

        native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture", {})
        listed = inventory.ListedSession(identity, 812, "fixture", owner.name, "top-level",
                                         home / ("." + source), "fixture", "fixture", "")
        with (patch.object(inventory, "listing", return_value=[listed]),
              patch.object(stop_resume, "_group_excludes_test_members", return_value=False),
              patch.object(stop_resume, "_stop_backend", return_value=family),
              patch.object(stop_resume, "_read_move_source", side_effect=read_source),
              patch.object(stop_resume, "_same_process", side_effect=still_running),
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(pane_reader, "native_process", return_value=native),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "_signal_process", side_effect=send_signal),
              patch.object(stop_resume, "_resume_move", side_effect=resume),
              patch.object(stop_resume, "_early_exit")):
            role_map.write_role_map(role_map.RoleMapChange("workers", destination, "Fixture selection.",
                                                         datetime.now(timezone.utc).isoformat()))
            if owner.kind == "test_producer":
                set_test_account(destination)
            if pool in ("stale", "live stale"):
                role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture edit.",
                                                             datetime.now(timezone.utc).isoformat()))
                if pool == "stale":
                    set_test_account("codex3")
                result, = stop_resume.move_sessions([identity], destination, why="Fixture stale target.",
                                                    intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT)
                self.assertIsInstance(result, stop_results.StopFailed if pool == "stale" else stop_results.ClaudeUp, result)
            elif pool == "after preflight":
                admit = moves.admit_group_member
                checked: list[moves.GroupAdmissionFence] = []

                def edit_pool(fence: moves.GroupAdmissionFence, target: str, **options: object
                              ) -> moves.MemberMoveClaim | moves.NoAdmittedMemberMove:
                    checked.append(fence)
                    role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture pool edit.",
                                                                 datetime.now(timezone.utc).isoformat()))
                    set_test_account("codex3")
                    run_admission = cast(Callable[..., moves.MemberMoveClaim | moves.NoAdmittedMemberMove], admit)
                    return run_admission(fence, target, **options)

                with patch.object(moves, "admit_group_member", side_effect=edit_pool):
                    refused, = stop_resume.move_sessions([identity], destination, why="Fixture pool edit.",
                                                         intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT)
                self.assertIsInstance(refused, stop_results.StopFailed)
                self.assertEqual(len(checked), 1)
                self.assertTrue(checked[0].revision)
            else:
                with patch.object(accounts, "eligible_producers", return_value=(owner,)):
                    result = accounts.move_workers(destination, follow_role=True)
                    if pool in ("blocked", "blocked retry", "clear retry"):
                        self.assertIsInstance(result, accounts.GroupMoveStartFailed)
                        original = moves.read_latest_request(identity)
                        assert isinstance(original, moves.LatestMoveRequest)
                        admitted = moves.native_group_claim(owner.id, identity)
                        assert isinstance(admitted, moves.MemberMoveClaim)
                        self.assertEqual(admitted.request.operation, original.request_id)
                        self.assertEqual(original.target, destination)
                        if pool == "clear retry":
                            self.assertEqual(moves.clear_moves(original.request_id), 1)
                            recovery = moves.read_latest_request(identity)
                            assert isinstance(recovery, moves.LatestMoveRequest)
                            self.assertEqual((recovery.request_id, recovery.target), (original.request_id, destination))
                            original = recovery
                        role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "Fixture pool edit.",
                                                                     datetime.now(timezone.utc).isoformat()))

                        def credits(label: str, now: datetime) -> accounts.TargetCanWork | accounts.CreditsOffTarget:
                            del now
                            return (accounts.CreditsOffTarget("Fixture credits are off.") if label == "codex3"
                                    else accounts.TargetCanWork())

                        with patch.object(accounts, "_codex_target_credit_block", side_effect=credits):
                            if pool in ("blocked retry", "clear retry"):
                                self.assertEqual(stop_resume.main(["retry", original.request_id, identity]), 0)
                            refused = accounts.move_workers("codex3", follow_role=True)
                        assert isinstance(refused, accounts.GroupMoveStartFailed)
                        self.assertIn("Fixture credits are off.", refused.stderr)
                        latest = moves.read_latest_request(identity)
                        if pool in ("blocked retry", "clear retry"):
                            self.assertIsInstance(latest, moves.NoLatestMoveRequest)
                        else:
                            self.assertEqual(latest, original)
                    else:
                        self.assertIsInstance(result, accounts.GroupMoveStarted)
        return resumed


if __name__ == "__main__":
    _ = unittest.main()
