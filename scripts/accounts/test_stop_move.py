"""Exercise a stop request with fixture accounts and fake process operations."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from io import StringIO
from itertools import count
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
from threading import Event
import time
import unittest
from typing import Self, cast, override
from unittest.mock import Mock, patch

from scripts.accounts import accounts, move_faults, moves, role_map
from scripts.accounts.home_test_support import scratch_account_home
from scripts.agents import inventory, pane_record, shutdown, stop_resume
from scripts.agents.test_support import write_machine_config
from scripts.herdr import pane_reader, herdr
from scripts.lib import conf, machines
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import accounts_page


SOURCE = "claude6"
TARGET = "claude5"
MEMBERS = ("started", "skipped", "superseded")
NATIVE = {name: fixture_runtime_id(f"stop-move-{name}") for name in MEMBERS}
PIDS = {NATIVE[name]: 101 + index for index, name in enumerate(MEMBERS)}


class RegistrationTime(datetime):
    at: datetime = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.at.timestamp(), tz)


def stage_group_move(group: accounts.ClaudeGroup, target: str, batch: str, now: datetime) -> None:
    """Publish a fixture selection and one queued member."""
    queued = moves.MoveMemberProgress(moves.MoveMember("queued", "fixture/queued"), moves.MoveQueued())
    progress = moves.MoveProgress(batch, group, target, "Fixture group move.", moves.MoveInitiator.HAND,
                                  now, (queued,), selection_id=batch, stop_allowed=True)
    moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), now))
    _ = accounts.set_group_account(group, target, why="Fixture group move.", move_id=batch, now=now)


class StopMoveTests(unittest.TestCase):
    home: Path = Path()
    staff_file: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.staff_file = self.home / "staff.json"
        _ = self.staff_file.write_text('{"schema": 2, "rows": []}', encoding="utf-8")
        notes = self.home / "notes"
        notes.mkdir()
        _ = self.enterContext(scratch_account_home(self.home, {
            "AGENT_NOTES_DIR": str(notes),
            "XDG_STATE_HOME": str(self.home / "state"),
            "STAFF_FILE": str(self.staff_file),
            "SHUTDOWN_STATE_DIR": str(self.home / "shutdown"),
        }))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf")
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf",
                                 "move.stop_margin_seconds=3\nmove.stuck_seconds=75\n")
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "notify.conf")
        write_machine_config(Path(os.environ["CONF_DIR"]))
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(role_map, "ssh_role_map", side_effect=AssertionError("The test used SSH.")))
        _ = self.enterContext(patch.object(pane_record, "RECORD_DIR", self.home / "panes"))
        _ = self.enterContext(patch.object(inventory, "listing", return_value=[]))
        _ = self.enterContext(patch.object(inventory, "showrunner_registrations",
                                           side_effect=AssertionError("The test read the showrunner registry.")))
        _ = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("The test started a process.")))
        for label in (SOURCE, TARGET, "claude4"):
            directory = self.home / f".{label}"
            directory.mkdir()
            login = f"{label}@example.invalid"
            _ = (notes / f"{label}.md").write_text(f"---\nlogin: {login}\n---\n", encoding="utf-8")
            _ = (directory / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}),
                                                       encoding="utf-8")
        ready = accounts.MoveTargetReady(accounts.NamedAccount(TARGET, self.home / f".{TARGET}"))
        _ = self.enterContext(patch.object(accounts, "check_move_target", return_value=ready))
        _ = self.enterContext(patch.object(stop_resume, "_record_launches"))
        _ = self.enterContext(patch.object(stop_resume, "_retire_prompt"))
        _ = self.enterContext(patch.object(stop_resume, "_send_move_push"))
        _ = self.enterContext(patch.object(move_faults, "send", return_value=True))
        _ = self.enterContext(patch.object(stop_resume, "_unit_restart_refusals", return_value={}))
        _ = self.enterContext(patch.object(stop_resume, "_stop_backend", return_value="claude"))
        _ = self.enterContext(patch.object(stop_resume, "_signal_process", side_effect=AssertionError("Unexpected signal.")))

    def group_members(self, group: accounts.ClaudeGroup) -> accounts.GroupMoveMembers:
        parent_id = staff.StaffId(fixture_runtime_id("stop-move-parent"))
        parent = staff.StaffRow(parent_id, "showrunner", "fixture", staff.STAFF_ROOT, current_session=parent_id)
        kind: staff.Kind = "producer" if group == "producers" else "unit"
        unit_type = staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit()
        rows = tuple(staff.StaffRow(staff.StaffId(identity), kind, name, staff.ReportsTo(parent_id),
                                   current_session=staff.StaffId(identity), unit_type=unit_type,
                                   home=staff.SessionHome(self.home / f".{SOURCE}"))
                     for name, identity in NATIVE.items())
        _ = self.staff_file.write_text(json.dumps({"schema": 2, "rows": [parent.to_json(), *(row.to_json() for row in rows)]}),
                                       encoding="utf-8")
        members = tuple(accounts.LiveStaffMoveMember(row, accounts.LiveGroupMember(
            row.current_session, row.name, group, self.home / f".{SOURCE}")) for row in rows)
        return accounts.GroupMoveMembers(members, (), False, frozenset(NATIVE.values()))

    def stop_group(self, group: accounts.ClaudeGroup) -> str:
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = accounts.main(["stop-move", group])
        self.assertEqual(code, 0, errors.getvalue())
        return output.getvalue()

    def host_command(self, arguments: tuple[str, ...], *, machine: str = role_map.ROLE_MAP_HOST) -> str:
        self.assertEqual(machine, role_map.ROLE_MAP_HOST)
        output, errors = StringIO(), StringIO()
        with (patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=True),
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(accounts.main(list(arguments)), 0, errors.getvalue())
        return output.getvalue()

    def write_selections(self, selections: dict[str, object]) -> None:
        path = checked_groups_file(role_map.groups_file())
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(selections), encoding="utf-8")

    def selections(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(role_map.groups_file().read_text(encoding="utf-8")))

    def test_stop_restores_the_exact_selection_only_when_it_still_owns_it(self) -> None:
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        history = accounts.roles_history_file()
        legacy = {"at": at.isoformat(), "role": "unit", "label": "default", "account_label": SOURCE}
        explicit = {"label": SOURCE, "move_id": "c" * 32, "cause": "by hand",
                    "window": "unknown", "why": "Previous choice.", "at": at.isoformat()}
        cases: tuple[tuple[str, accounts.ClaudeGroup, dict[str, object]], ...] = (
            ("explicit", "units", {"units": explicit}),
            ("legacy default", "units", {"units": "default"}),
            ("inherited", "producers", {"showrunners": explicit}),
            ("unconfigured", "units", {}),
            ("newer", "units", {"units": explicit}),
            ("changed inheritance", "producers", {"showrunners": explicit}),
        )
        for index, (case, group, previous) in enumerate(cases, start=1):
            with self.subTest(selection=case):
                self.write_selections(previous)
                if case == "legacy default":
                    _ = history.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
                    self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount(SOURCE, self.home / f".{SOURCE}"))
                batch = f"{index:032x}"
                stage_group_move(group, TARGET, batch, at)
                expected: dict[str, object]
                if case == "newer":
                    expected = {"units": {**explicit, "move_id": "f" * 32, "label": "claude4"}}
                    self.write_selections(expected)
                elif case == "changed inheritance":
                    _ = accounts.set_group_account("showrunners", "claude4", why="New parent selection.")
                    expected = {"showrunners": self.selections()["showrunners"]}
                else:
                    expected = previous
                with patch.object(moves, "group_batch_live", return_value=False):
                    _ = self.stop_group(group)
                self.assertEqual(self.selections(), expected)
                if case == "legacy default":
                    self.assertEqual(accounts.role_account("unit"), accounts.NamedAccount(SOURCE, self.home / f".{SOURCE}"))
                    original, stopped_entry = (cast(dict[str, object], json.loads(line))
                                               for line in history.read_text(encoding="utf-8").splitlines())
                    self.assertEqual(original, legacy)
                    self.assertEqual(stopped_entry["move_id"], batch)
                    self.assertIs(stopped_entry["stopped"], True)
                self.assertIsInstance(moves.group_stop_request(group, batch, batch), moves.GroupStopRequest)
                if case == "changed inheritance":
                    stopped = moves.read_tracked_move(batch).progress.stopped
                    assert isinstance(stopped, moves.StoppedGroupMove)
                    self.assertEqual((stopped.source, stopped.restored_account), (SOURCE, "claude4"))
                moves.finish_move_progress(moves.read_tracked_move(batch))

    def test_move_saves_progress_before_it_publishes_the_selection(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        previous = self.selections()
        members = self.group_members("units")
        write = role_map.write_role_map
        published: list[str] = []

        def publish(change: accounts.RoleMapChange | role_map.WorkersClaudeRouteChange, *,
                    resolve_legacy_group_source: role_map.LegacyGroupSourceResolver) -> None:
            self.assertIsInstance(change, accounts.RoleMapChange)
            assert isinstance(change, accounts.RoleMapChange)
            self.assertEqual(self.selections(), previous)
            batches = moves.open_group_batches("units")
            self.assertEqual([record.progress.batch_id for record in batches], [change.move_id])
            self.assertEqual(batches[0].progress.selection_id, change.move_id)
            selection = batches[0].progress.previous_selection
            assert isinstance(selection, moves.PreviousExplicitSelection)
            self.assertEqual((selection.entry, selection.source), (previous["units"], SOURCE))
            write(change, resolve_legacy_group_source=resolve_legacy_group_source)
            published.append(change.move_id)

        with (patch.object(accounts, "group_move_members", return_value=members),
              patch.object(accounts, "move_sessions", return_value=()),
              patch.object(role_map, "write_role_map", side_effect=publish)):
            self.assertIsInstance(accounts.move_group("units", TARGET), accounts.GroupMoveStarted)

        self.assertEqual(len(published), 1)
        self.assertEqual(accounts.group_accounts().get("units"), TARGET)

    def test_second_stop_completes_the_restore_after_the_batch_ends(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        previous = self.selections()
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        batch = "a" * 32
        stage_group_move("units", TARGET, batch, at)

        with (patch.object(accounts, "_restore_group_selection", side_effect=RuntimeError("Fixture interrupted the restore.")),
              self.assertRaisesRegex(RuntimeError, "Fixture interrupted the restore")):
            _ = accounts.stop_group_move("units")

        self.assertEqual(accounts.group_accounts().get("units"), TARGET)
        request = moves.group_stop_request("units", batch, batch)
        assert isinstance(request, moves.GroupStopRequest)
        moves.finish_stopped_group_batch(moves.read_tracked_move(batch), request)
        ended = moves.read_tracked_move(batch)
        self.assertIsInstance(ended.ended, datetime)
        assert isinstance(ended.progress.stopped, moves.StoppedGroupMove)
        self.assertFalse(ended.progress.stopped.restored)
        self.assertIsInstance(moves.pending_group_restore("units"), moves.PendingGroupRestore)

        unrelated_id = "f" * 32
        unrelated = replace(ended, progress=replace(ended.progress, batch_id=unrelated_id, stop_allowed=False))
        moves.write_move_progress(unrelated)
        with patch.object(moves, "read_tracked_move", wraps=moves.read_tracked_move) as read:
            _ = self.stop_group("units")

        self.assertEqual(self.selections(), previous)
        self.assertLessEqual(sum(call.args == (unrelated_id,) for call in read.call_args_list), 1)
        self.assertEqual(moves.read_tracked_move(unrelated_id), unrelated)
        restored = moves.read_tracked_move(batch).progress.stopped
        assert isinstance(restored, moves.StoppedGroupMove)
        self.assertTrue(restored.restored)
        self.assertIsNone(moves.pending_group_restore("units"))
        recovered = moves.group_stop_request("units", batch, batch)
        assert isinstance(recovered, moves.GroupStopRequest)
        self.assertTrue(recovered.revision)

    def test_stop_preserves_legacy_individual_batches_and_their_requests(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Current selection.")
        previous = self.selections()
        at = datetime.now(timezone.utc)
        path = moves.store_file().parent / "move-progress"
        path.mkdir(parents=True, exist_ok=True)
        for index, state in enumerate((moves.MoveQueued(), moves.MemberMoved(at, timedelta(), target=TARGET)), start=1):
            identity = fixture_runtime_id(f"legacy move {index}")
            batch = f"{index:032x}"
            row = moves.MoveMemberProgress(moves.MoveMember(identity, "legacy member"), state)
            progress = moves.MoveProgress(batch, "units", TARGET, "", moves.MoveInitiator.HAND, at, (row,))
            encoded = cast(dict[str, object], json.loads(moves.encode_move_progress(
                moves.TrackedMove(progress, moves.ClaimOwner(4321, "expired"), at))))
            _ = encoded.pop("stop_allowed", None)
            _ = (path / f"{batch}.json").write_text(json.dumps(encoded))
            moves.write_latest_request(identity, moves.LatestMoveRequest(batch, TARGET))

        before = {file: file.read_bytes() for file in path.glob("*.json")}
        requests = moves.pending_move_requests()
        with self.assertRaisesRegex(accounts.AccountsError, "No units move is running"):
            _ = accounts.stop_group_move("units")
        self.assertEqual({file: file.read_bytes() for file in path.glob("*.json")}, before)
        self.assertEqual(moves.pending_move_requests(), requests)
        self.assertEqual(self.selections(), previous)

    def test_individual_retry_and_plain_group_batch_can_run_after_stop(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        selection = "a" * 32
        stage_group_move("units", TARGET, selection, datetime.now(timezone.utc))
        with patch.object(moves, "group_batch_live", return_value=False):
            _ = self.stop_group("units")
        self.assertTrue(accounts.group_completion_paused("units"))
        _ = self.group_members("units")
        mac = self.home / "mac"
        identity = NATIVE["started"]
        request_id = "b" * 32
        old = stop_resume.LiveMoveSource(stop_resume.ClaudeUp(identity, "w1:p1", TARGET), PIDS[identity], "fixture")

        def resume(reference: str, target: str, *arguments: object) -> stop_resume.ClaudeUp:
            del arguments
            self.assertEqual((reference, target), (identity, SOURCE))
            running, = (progress for progress in moves.read_move_progress() if progress.active)
            self.assertEqual(running.group, "units")
            self.assertFalse(running.stop_allowed)
            self.assertNotIn("data-stop-move", accounts_page.moves_dialog((running,), timezone.utc))
            card = accounts_page.moves_board((running,), datetime.now(timezone.utc), timezone.utc,
                                             shown_after_end=timedelta())
            self.assertNotIn("data-stop-move", card)
            self.assertEqual(moves.open_group_batches("units"), ())
            self.assertEqual(moves.group_member_admissions(running.batch_id),
                             {identity: moves.GroupMemberAdmission(identity, identity, target)})
            return stop_resume.ClaudeUp(identity, "w1:p1", target)

        for invocation in ("retry", "batch"):
            with (self.subTest(invocation=invocation), ExitStack() as fixture,
                  patch.object(stop_resume, "_stop_move", return_value=stop_resume.NotRunning(identity)),
                  patch.object(stop_resume, "_resume_move", side_effect=resume) as resumed):
                if invocation == "batch":
                    _ = cast(object, fixture.enter_context(patch.dict(os.environ, {
                        "HOME": str(mac), "XDG_STATE_HOME": str(mac / "state"),
                    })))
                    _ = fixture.enter_context(patch.object(role_map, "is_role_map_host", return_value=False))
                    _ = fixture.enter_context(patch.object(role_map, "ssh_role_map", side_effect=self.host_command))
                    _ = fixture.enter_context(patch.object(stop_resume, "_load_batch_modules"))
                    arguments = ["batch", "--group", "units", "--log", str(self.home / "plain-batch.log"), "--", identity]
                    sources = [stop_resume.StoppedMoveSource()]
                else:
                    moves.write_latest_request(identity, moves.LatestMoveRequest(request_id, "group:units"))
                    arguments = ["retry", request_id]
                    sources = [old, stop_resume.StoppedMoveSource()]
                with (patch.object(stop_resume, "_read_move_source", side_effect=sources),
                      redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                    self.assertEqual(stop_resume.main(arguments), 0, errors.getvalue())
                resumed.assert_called_once()
        self.assertEqual(moves.remote_group_batches("units"), ())

    def test_mac_checks_the_host_once_for_each_admission(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        batch = "a" * 32
        stage_group_move("units", TARGET, batch, at)
        intent = moves.SelectedGroupMove("units", batch)
        admitted: list[str] = []
        mac = self.home / "mac"

        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=self.host_command) as host):
            for selection, outcome in ((moves.SelectedGroupMove("units", "f" * 32), "stale"),
                                       (intent, "current"), (intent, "stopped")):
                with self.subTest(selection=outcome):
                    host.reset_mock()
                    if outcome == "current":
                        with accounts.group_member_admission(selection, batch):
                            with patch.object(moves, "group_batch_live", return_value=False):
                                _ = self.host_command(("stop-move", "units"))
                            admitted.append(outcome)
                    else:
                        with (self.assertRaises(moves.GroupAdmissionClosed),
                              accounts.group_member_admission(selection, batch)):
                            admitted.append(outcome)
                    host.assert_called_once_with(("group-move-check", "units", batch, selection.selection_id))
        self.assertEqual(admitted, ["current"])

    def test_stop_reports_a_mac_batch_at_the_deadline_and_ignores_an_expired_registration(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        now = datetime.now(timezone.utc)
        _ = write_config_fixture(conf.path("accounts"), "remote_group_registration_expiry_seconds=90\n")
        selection, live, expired = "a" * 32, "b" * 32, "c" * 32
        stage_group_move("units", TARGET, selection, now)
        previous_choice = moves.read_previous_selection("units", selection)
        assert isinstance(previous_choice, moves.PreviousExplicitSelection)
        progress = replace(moves.read_tracked_move(selection).progress, previous_selection=previous_choice)
        mac = self.home / "mac"
        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=self.host_command),
              patch.object(socket, "gethostname", return_value="mac.fixture")):
            live_progress = replace(progress, batch_id=live)
            moves.write_move_progress(moves.TrackedMove(live_progress, moves.own_claim_owner(), now))
            accounts.register_group_batch("units", live_progress)
        owner = moves.ClaimOwner(os.getpid(), "fixture")
        older = replace(progress, batch_id=expired, machine="mac")
        with (patch.object(RegistrationTime, "at", now - timedelta(days=1)),
              patch.object(moves, "datetime", RegistrationTime)):
            moves.register_remote_group_batch("units", expired, selection,
                                              moves.encode_move_progress(moves.TrackedMove(older, owner, now)))

        registered = {batch.batch_id: batch for batch in moves.remote_group_batches("units")}
        self.assertEqual(set(registered), {live, expired})
        for batch in registered.values():
            self.assertEqual((batch.selection_id, batch.machine, batch.pid), (selection, "mac", os.getpid()))
        self.assertLess(registered[expired].expires, now)
        self.assertGreater(registered[live].expires, now)
        self.assertEqual(registered[expired].expires, now - timedelta(days=1) + timedelta(seconds=90))
        host_record = moves.read_tracked_move(live)
        self.assertEqual(host_record.progress.previous_selection, previous_choice)
        self.assertEqual(host_record.remote_expires, registered[live].expires)
        running, = (item for item in moves.read_move_progress() if item.batch_id == live)
        self.assertTrue(running.active)
        dialog = accounts_page.moves_dialog((running,), timezone.utc)
        self.assertIn(f'data-show-move-progress="{live}">Show</button>', dialog)
        card = accounts_page.moves_board((running,), now, timezone.utc, shown_after_end=timedelta())
        self.assertIn('data-stop-move="units">Stop move</button>', card)

        drain_clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))
        with (patch.object(moves, "group_batch_live", return_value=False),
              patch.object(accounts, "time", drain_clock)):
            lines = self.stop_group("units").splitlines()

        self.assertEqual(lines.count("Result for the Mac batch comes on the Moves page."), 1)
        self.assertEqual(sum("expired" in line.lower() for line in lines), 1)
        self.assertIsNone(moves.group_stop_request("units", expired, ""))
        self.assertIsInstance(moves.group_stop_request("units", live, ""), moves.GroupStopRequest)

    def test_a_running_mac_batch_renews_its_host_record_during_resume(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "remote_group_registration_expiry_seconds=90\n")
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        now = datetime.now(timezone.utc)
        batch = "a" * 32
        _ = accounts.set_group_account("units", TARGET, why="Fixture Mac move.", move_id=batch)
        _ = self.group_members("units")
        identity = NATIVE["started"]
        mac = self.home / "mac"
        resume_started = Event()
        lease_renewed = Event()
        finish = Event()
        observed: list[tuple[datetime, datetime]] = []

        def advance(_interval: float) -> bool:
            if not resume_started.wait(TEST_HANG_GUARD_SECS):
                return True
            if not lease_renewed.is_set():
                return finish.is_set()
            return finish.wait(TEST_HANG_GUARD_SECS)

        def transport(arguments: tuple[str, ...]) -> str:
            if arguments[0] != "group-move-register":
                return self.host_command(arguments)
            self.assertEqual(arguments[2], batch)
            renewals = sum(at > now for at, _ in observed)
            at = now + timedelta(seconds=50 * (renewals + 1)) if resume_started.is_set() else now
            with (patch.object(RegistrationTime, "at", at), patch.object(moves, "datetime", RegistrationTime)):
                result = self.host_command(arguments)
            with patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}):
                record = moves.read_tracked_move(batch)
                assert record.remote_expires is not None
                observed.append((at, record.remote_expires))
            if at >= now + timedelta(seconds=100):
                lease_renewed.set()
            return result

        def resume(reference: str, target: str, *arguments: object) -> stop_resume.ClaudeUp:
            del arguments
            resume_started.set()
            self.assertTrue(lease_renewed.wait(TEST_HANG_GUARD_SECS), "The host registration did not renew.")
            return stop_resume.ClaudeUp(reference, "w1:p1", target)

        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=transport),
              patch.object(accounts, "Event", return_value=Mock(wraps=finish, wait=advance)),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(stop_resume, "_resume_move", side_effect=resume)):
            try:
                result, = stop_resume.move_sessions([identity], TARGET, why="Fixture move.",
                                                    intent=moves.SelectedGroupMove("units", batch, batch))
                self.assertIsInstance(result, stop_resume.ClaudeUp)
            finally:
                finish.set()

        self.assertEqual([at for at, _ in observed if at > now], [now + timedelta(seconds=50), now + timedelta(seconds=100)])
        self.assertGreater(observed[-1][0], observed[0][1])
        for at, expiry in observed:
            self.assertEqual(expiry, at + timedelta(seconds=90))
        closed = moves.read_tracked_move(batch)
        self.assertIsInstance(closed.ended, datetime)
        self.assertIsNone(closed.remote_expires)
        self.assertEqual(closed.progress.moved_count, 1)

    def test_stop_at_its_deadline_keeps_a_live_resume_and_its_request(self) -> None:
        self.assertGreaterEqual(conf.read("accounts").whole("group_stop_drain_seconds"), 60)
        _ = write_config_fixture(conf.path("accounts"), "group_stop_drain_seconds=64\n")
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        now = datetime.now(timezone.utc)
        for index, handoff in enumerate((False, True), start=1):
            with self.subTest(handoff=handoff):
                batch = f"{index:032x}"
                stage_group_move("units", TARGET, batch, now)
                staged = moves.read_tracked_move(batch)
                identity = fixture_runtime_id(f"resume at the deadline {index}")
                member = moves.MoveMemberProgress(moves.MoveMember(identity, "fixture/resuming"),
                                                  moves.MemberMoving(now, TARGET, stopped=True))
                parent, child = moves.ClaimOwner(4321, "parent"), moves.ClaimOwner(4322, "child")
                active = replace(staged, owner=parent if handoff else child,
                                 progress=replace(staged.progress, members=(member,)))
                moves.write_move_progress(active)
                request = moves.LatestMoveRequest(batch, TARGET)
                moves.write_latest_request(identity, request)

                def batch_is_live(record: moves.TrackedMove) -> bool:
                    if record.owner == child:
                        return True
                    moves.write_move_progress(replace(record, owner=child))
                    return False

                elapsed = Mock(side_effect=count(step=16))
                delay = Mock(return_value=None)
                clock = Mock(wraps=time, monotonic=elapsed, sleep=delay)
                with (patch.object(moves, "group_batch_live", side_effect=batch_is_live),
                      patch.object(accounts, "time", clock)):
                    output = self.stop_group("units")

                self.assertIn("fixture/resuming: still resuming", output)
                self.assertNotIn("1 not moved", output)
                self.assertIn("Stop requested for units -> claude5", output)
                self.assertEqual(delay.call_count, 3)
                current = moves.read_tracked_move(batch)
                self.assertIsInstance(current.ended, moves.MoveNotEnded)
                self.assertEqual(current.owner, child)
                self.assertEqual(moves.read_latest_request(identity), request)
                moves.finish_move_progress(current)

    def test_stop_reports_the_members_and_final_counts_for_an_ended_owner(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        batch = "b" * 32
        stage_group_move("units", TARGET, batch, at)
        saved = moves.read_tracked_move(batch)
        moved = moves.MoveMemberProgress(moves.MoveMember("moved", "fixture/moved"),
                                          moves.MemberMoved(at + timedelta(seconds=1), timedelta(seconds=1), "start", TARGET))
        later = moves.MoveMemberProgress(moves.MoveMember("later", "fixture/later"), moves.MoveQueued())
        moves.write_move_progress(replace(saved, progress=replace(saved.progress,
                                                                 members=(moved, *saved.progress.members, later))))
        output, errors = StringIO(), StringIO()
        with (patch.object(moves, "group_batch_live", return_value=False),
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(shutdown.main(["stop-move", "units"]), 0, errors.getvalue())
        self.assertEqual(output.getvalue().splitlines(), [
            "fixture/queued: not moved, stays on claude6.",
            "fixture/later: not moved, stays on claude6.",
            "Stopped units -> claude5: 1 of 3 moved, 2 not moved. The 2 stay on claude6.",
        ])
        log = self.home / "move-back.log"
        with patch.object(accounts, "move_sessions", return_value=(stop_resume.ClaudeUp("moved", "w1:p1", SOURCE),)) as move:
            self.assertEqual(accounts.main(["console-move-back", "--log", str(log), batch]), 0)
        move.assert_called_once()
        self.assertEqual(move.call_args.args, (("moved",), SOURCE))
        self.assertEqual(accounts.group_accounts().get("units"), SOURCE)

        mixed_batch = "c" * 32
        stage_group_move("units", TARGET, mixed_batch, at)
        mixed = moves.read_tracked_move(mixed_batch)
        other_account = replace(later, source_account="claude4")
        moves.write_move_progress(replace(mixed, progress=replace(mixed.progress,
                                                                members=(*mixed.progress.members, other_account))))
        with patch.object(moves, "group_batch_live", return_value=False):
            self.assertEqual(self.stop_group("units").splitlines(), [
                "fixture/queued: not moved, stays on claude6.",
                "fixture/later: not moved, stays on claude4.",
                "Stopped units -> claude5: 0 of 2 moved, 2 not moved.",
            ])

    def test_stop_cancels_the_quota_wait_as_the_lock_becomes_free(self) -> None:
        _ = accounts.set_group_account("units", TARGET, why="Current selection.")
        previous = self.selections()
        members = self.group_members("units")
        stopped_batches: list[str] = []
        drain_clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))
        with ExitStack() as quota:
            _ = quota.enter_context(accounts.claim_group_selection("units", moves.GroupLockHolder.QUOTA_CHECK))

            def accept_stop(_seconds: float) -> None:
                waiting, = moves.open_group_batches("units")
                stopped_batches.append(waiting.progress.batch_id)
                _ = self.stop_group("units")
                quota.close()

            wait_clock = Mock(wraps=time, sleep=Mock(side_effect=accept_stop))
            with (patch.object(accounts, "group_move_members", return_value=members),
                  patch.object(accounts, "move_sessions") as move,
                  patch.object(accounts, "time", drain_clock), patch.object(moves, "time", wait_clock)):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    _ = accounts.main(["move", "units", TARGET])

        move.assert_not_called()
        self.assertEqual(len(stopped_batches), 1)
        self.assertIsInstance(moves.group_stop_request("units", stopped_batches[0], ""), moves.GroupStopRequest)
        self.assertEqual(self.selections(), previous)

    def test_stop_preserves_a_recovery_request_saved_before_a_row_claim(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        batch = "a" * 32
        stage_group_move("units", TARGET, batch, datetime.now(timezone.utc))
        _ = self.group_members("units")
        identity = NATIVE["skipped"]
        recovery = moves.LatestMoveRequest("b" * 32, "claude4", owner=moves.ClaimOwner(4321, "exited"))
        original_lock = cast(Callable[..., object], getattr(stop_resume, "_lock_move_row"))
        drain_clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))

        def stop_after_lock(*args: object, **kwargs: object) -> object:
            row = original_lock(*args, **kwargs)
            self.assertIsInstance(row, stop_resume.LockedMoveRow)
            moves.write_latest_request(identity, recovery)
            _ = self.stop_group("units")
            return row

        with (patch.object(stop_resume, "_lock_move_row", side_effect=stop_after_lock) as lock,
              patch.object(accounts, "time", drain_clock)):
            result = stop_resume.move_sessions([identity], TARGET, why="Fixture move.", user_command=True,
                                                intent=moves.SelectedGroupMove("units", batch, batch))

        lock.assert_called_once()
        self.assertIsInstance(result[0], moves.MoveStoppedByUser)
        self.assertEqual(moves.read_latest_request(identity), recovery)

    def test_retry_uses_the_admitted_target_before_the_stopped_batch_finishes(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        batch = "a" * 32
        stage_group_move("units", TARGET, batch, datetime.now(timezone.utc))
        _ = self.group_members("units")
        identity = NATIVE["started"]
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"))
        self.assertTrue(moves.save_group_member_admission(batch, identity, identity, TARGET))
        clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))
        with patch.object(accounts, "time", clock):
            _ = self.stop_group("units")
        self.assertEqual(accounts.group_accounts().get("units"), SOURCE)
        self.assertEqual(moves.read_latest_request(identity), moves.LatestMoveRequest(batch, "group:units"))
        with (patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "move_sessions", return_value=(stop_resume.ClaudeUp(identity, "w1:p1", TARGET),)) as move,
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry", batch]), 0, errors.getvalue())
        move.assert_called_once()
        self.assertEqual(move.call_args.args, ([identity], TARGET))
        self.assertEqual(move.call_args.kwargs["intent"], moves.ExplicitMoveTarget.GROUP_ACCOUNT)

    def test_mac_checks_the_host_before_retrying_a_held_row(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        batch = "a" * 32
        _ = accounts.set_group_account("units", TARGET, why="Fixture Mac move.", move_id=batch)
        _ = self.group_members("units")
        identity = NATIVE["skipped"]
        mac = self.home / "mac"
        drain_clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))
        stopped = False

        def accept_stop(_deadline: float) -> bool:
            nonlocal stopped
            if stopped:
                return False
            _ = self.host_command(("stop-move", "units"))
            stopped = True
            return True

        original_lock = cast(Callable[..., object], getattr(stop_resume, "_lock_move_row"))
        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=self.host_command),
              patch.object(accounts, "time", drain_clock),
              patch.object(stop_resume.MoveHolderWatch, "watch_locally"),
              patch.object(stop_resume, "_lock_move_row", wraps=original_lock) as lock,
              patch.object(stop_resume, "_await_row_operation", side_effect=accept_stop) as wait,
              staff.slot_operation(identity, "fixture")):
            rows = stop_resume.move_sessions([identity], TARGET, why="Fixture move.", user_command=True,
                                             intent=moves.SelectedGroupMove("units", batch, batch))
            self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)

        wait.assert_called_once()
        lock.assert_called_once()
        self.assertIsInstance(rows[0], moves.MoveStoppedByUser)

    def test_mac_signal_saves_a_recovery_target_before_the_batch_exits(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        batch = "a" * 32
        _ = accounts.set_group_account("units", TARGET, why="Fixture Mac move.", move_id=batch)
        _ = self.group_members("units")
        identity = NATIVE["started"]
        mac = self.home / "mac"
        pid = PIDS[identity]
        source = stop_resume.LiveMoveSource(stop_resume.ClaudeUp(identity, "w1:p1", SOURCE), pid, "fixture")
        process = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture", {})
        saved: list[moves.LatestMoveRequest] = []
        drain_clock = Mock(wraps=time, monotonic=Mock(side_effect=count(step=1_000)), sleep=Mock(return_value=None))

        def exit_after_signal(signal_pid: int, sent: signal.Signals) -> None:
            self.assertEqual((signal_pid, sent), (pid, signal.SIGTERM))
            request = moves.read_latest_request(identity)
            assert isinstance(request, moves.LatestMoveRequest)
            saved.append(request)
            self.assertEqual(moves.group_member_admissions(batch), {
                identity: moves.GroupMemberAdmission(identity, identity, TARGET),
            })
            self.assertFalse(moves.save_group_member_admission(batch, identity, identity, SOURCE))
            raise SystemExit("Fixture batch exit.")

        with (patch.dict(os.environ, {"HOME": str(mac), "XDG_STATE_HOME": str(mac / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=self.host_command),
              patch.object(stop_resume, "_read_move_source", return_value=source),
              patch.object(stop_resume, "_same_process", return_value=True),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (pid,))),
              patch.object(pane_reader, "native_process", return_value=process),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "_signal_process", side_effect=exit_after_signal),
              patch.object(stop_resume, "_resume_move") as resume,
              patch.object(accounts, "time", drain_clock)):
            with self.assertRaisesRegex(SystemExit, "Fixture batch exit"):
                _ = stop_resume.move_sessions([identity], TARGET, why="Fixture move.", user_command=True,
                                              intent=moves.SelectedGroupMove("units", batch, batch))
            record = moves.read_tracked_move(batch)
            untouched = NATIVE["skipped"]
            queued = moves.MoveMemberProgress(moves.MoveMember(untouched, "fixture/skipped"), moves.MoveQueued())
            moves.write_latest_request(untouched, moves.LatestMoveRequest(batch, "group:units"))
            moves.write_move_progress(replace(record, owner=moves.ClaimOwner(4321, "fixture owner exited"),
                                              progress=replace(record.progress, members=(*record.progress.members, queued))))
            self.assertIn("Result for the Mac batch comes on the Moves page.", self.host_command(("stop-move", "units")))
            pending, = saved
            self.assertEqual(moves.read_latest_request(identity), pending)
            self.assertEqual(moves.group_admission_target(batch, identity), TARGET)
            accounts.recover_local_group_batches("units")
            recovered = moves.read_latest_request(identity)
            assert isinstance(recovered, moves.LatestMoveRequest)
            self.assertEqual(recovered.target, TARGET)
            self.assertIsInstance(moves.read_latest_request(untouched), moves.NoLatestMoveRequest)
        resume.assert_not_called()
        reported = moves.read_tracked_move(batch)
        self.assertIsInstance(reported.ended, datetime)
        self.assertIsInstance(reported.progress.stopped, moves.StoppedGroupMove)
        finished = {row.member.reference: row.state for row in reported.progress.members}
        unfinished = finished[identity]
        assert isinstance(unfinished, moves.MemberMoveFailed)
        self.assertTrue(unfinished.stopped)
        skipped = finished[untouched]
        assert isinstance(skipped, moves.MemberMoveFailed)
        self.assertFalse(skipped.stopped)
        self.assertIs(skipped.failure_kind, moves.MoveFailureKind.MOVE_ENDED)
        dialog = accounts_page.moves_dialog((reported.progress,), timezone.utc)
        self.assertIn("not moved", dialog)
        self.assertIn('<td class="left">fixture/skipped</td>'
                      + '<td class="left"><strong>Not moved.</strong> The move ended before it reached this row.</td>'
                      + f'<td class="left">{skipped.ended:%H:%M:%S}</td>', dialog)
        self.assertNotIn("Move fixture/skipped again", dialog)
        self.assertEqual(accounts.group_accounts().get("units"), SOURCE)

    def test_move_back_uses_the_source_of_each_stopped_batch(self) -> None:
        _ = accounts.set_group_account("units", "claude4", why="Original selection.")
        at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        older, newer = "d" * 32, "e" * 32
        stage_group_move("units", SOURCE, older, at)
        stage_group_move("units", TARGET, newer, at + timedelta(seconds=1))
        cases = ((older, fixture_runtime_id("older member"), "claude4", SOURCE),
                 (newer, fixture_runtime_id("newer member"), SOURCE, TARGET))
        for batch, identity, source, target in cases:
            with self.subTest(batch=batch, source=source):
                saved = moves.read_tracked_move(batch)
                moved = moves.MoveMemberProgress(moves.MoveMember(identity, identity),
                                                 moves.MemberMoved(at, timedelta(), target=target))
                moves.write_move_progress(replace(saved, progress=replace(saved.progress, members=(moved, *saved.progress.members))))

        with patch.object(moves, "group_batch_live", return_value=False):
            _ = self.stop_group("units")

        for batch, identity, source, target in cases:
            with self.subTest(batch=batch, source=source):
                stopped = moves.read_tracked_move(batch).progress.stopped
                assert isinstance(stopped, moves.StoppedGroupMove)
                self.assertEqual(stopped.source, source)
                result = (stop_resume.ClaudeUp(identity, "w1:p1", source),)
                with patch.object(accounts, "move_sessions", return_value=result) as move:
                    self.assertEqual(accounts.main(["console-move-back", "--log", str(self.home / "back.log"), batch]), 0)
                move.assert_called_once()
                self.assertEqual(move.call_args.args, ((identity,), source))
        self.assertEqual(accounts.group_accounts().get("units"), SOURCE)

        record = moves.read_tracked_move(newer)
        moves.write_move_progress(replace(record, progress=replace(record.progress, machine="Nates-MacBook-Pro-2023")))
        with (patch.object(role_map, "ssh_role_map", return_value="") as ssh,
              patch.object(machines, "this_machine", return_value=role_map.ROLE_MAP_HOST),
              patch.object(accounts, "move_sessions") as move):
            self.assertEqual(accounts.main(["console-move-back", "--log", str(self.home / "remote-back.log"), newer]), 0)
        ssh.assert_called_once_with(("group-move-back-start", newer), machine="mac")
        move.assert_not_called()

    def test_stop_skips_unsignalled_members_and_resumes_the_signalled_member(self) -> None:
        _ = accounts.set_group_account("units", SOURCE, why="Previous selection.")
        members = self.group_members("units")
        previous = self.selections()
        stopping = Event()
        finish = Event()
        signalled: list[int] = []
        signal_receipts: list[bool] = []
        started = NATIVE["started"]
        request_stop = moves.request_group_stop

        def source(member: stop_resume.ResolvedMoveMember, identity: str, record: staff.StaffSnapshot, *,
                   check_presence: bool) -> stop_resume.LiveMoveSource:
            del member, record, check_presence
            return stop_resume.LiveMoveSource(stop_resume.ClaudeUp(identity, "w1:p1", SOURCE), PIDS[identity], "fixture")

        def conversation(identity: str, kind: str) -> herdr.LiveConversation:
            self.assertEqual(kind, "claude")
            if identity != started:
                self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS), "The test did not release the unsignalled member.")
            return herdr.LiveConversation("claude", (PIDS[identity],))

        def process(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            self.assertEqual(kind, "claude")
            identity = next(identity for identity, member_pid in PIDS.items() if member_pid == pid)
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture", {})

        def process_live(pid: int, start: str) -> bool:
            self.assertEqual(start, "fixture")
            if pid in signalled:
                self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS))
            return pid not in signalled

        def send_signal(pid: int, sent: signal.Signals) -> None:
            self.assertEqual(sent, signal.SIGTERM)
            signal_receipts.append(any(moves.group_admission_target(batch.batch_id, started) == TARGET
                                       for batch in moves.read_move_progress()))
            signalled.append(pid)
            stopping.set()

        def accept_stop(group: accounts.ClaudeGroup, batches: set[str], selections: set[str], *,
                        restore: moves.PendingGroupRestore | None, now: datetime, paused_revision: str = "") -> None:
            request_stop(group, batches, selections, restore=restore, now=now, paused_revision=paused_revision)
            finish.set()

        publish = moves.write_move_progress

        def record(progress: moves.TrackedMove) -> None:
            publish(progress)
            if any(row.member.reference == started and isinstance(row.state, moves.MemberMoving) and row.state.stopped
                   for row in progress.progress.members):
                stopping.set()

        def resume(identity: str, account: str, *arguments: object) -> stop_resume.ClaudeUp:
            del arguments
            # A signalled member resumes as soon as it stops. The stop request can arrive later.
            self.assertEqual((identity, account), (started, TARGET))
            return stop_resume.ClaudeUp(identity, "w1:p1", account)

        def move_group() -> None:
            try:
                result = accounts.move_group("units", TARGET)
                self.assertTrue(finish.is_set(), f"The move ended before the test requested a stop. {result!r}")
            finally:
                stopping.set()

        newer = moves.LatestMoveRequest("a" * 32, "claude4")
        with (patch.object(accounts, "group_move_members", return_value=members),
              patch.object(stop_resume, "_read_move_source", new=source),
              patch.object(herdr, "read_conversation", new=conversation),
              patch.object(pane_reader, "native_process", new=process),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "_same_process", new=process_live),
              patch.object(stop_resume, "_signal_process", new=send_signal),
              patch.object(stop_resume, "_resume_move", side_effect=resume) as resumes,
              patch.object(moves, "request_group_stop", side_effect=accept_stop),
              patch.object(moves, "write_move_progress", new=record),
              ThreadPoolExecutor(max_workers=1) as executor):
            future = executor.submit(move_group)
            try:
                self.assertTrue(stopping.wait(TEST_HANG_GUARD_SECS), "The fixture never recorded the first stop.")
                if not signalled:
                    future.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(signalled, [PIDS[started]])
                self.assertEqual(signal_receipts, [True])
                pending, = moves.read_move_progress()
                for identity in NATIVE.values():
                    request = moves.read_latest_request(identity)
                    assert isinstance(request, moves.LatestMoveRequest)
                    self.assertEqual(request.request_id, pending.batch_id)
                with moves.claim_lock():
                    moves.write_latest_request(NATIVE["superseded"], newer)
                output = self.stop_group("units")
                self.assertEqual(output.splitlines(), [
                    "fixture/skipped: not moved, stays on claude6.",
                    "fixture/superseded: not moved, stays on claude6.",
                    "Stopped units -> claude5: 1 of 3 moved, 2 not moved. The 2 stay on claude6.",
                ])
            finally:
                finish.set()
            future.result(timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(signalled, [PIDS[started]])
        resumes.assert_called_once()
        self.assertEqual(self.selections(), previous)
        for identity in (started, NATIVE["skipped"]):
            self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
        self.assertEqual(moves.read_latest_request(NATIVE["superseded"]), newer)
        finished = moves.read_tracked_move(pending.batch_id)
        self.assertIsInstance(finished.ended, datetime)
        self.assertFalse(finished.progress.active)
        self.assertIsInstance(finished.progress.stopped, moves.StoppedGroupMove)
        self.assertEqual((finished.progress.moved_count, finished.progress.not_moved_count), (1, 2))
        self.assertEqual([row.state.target for row in finished.progress.members if isinstance(row.state, moves.MemberMoved)],
                         [TARGET])


if __name__ == "__main__":
    _ = unittest.main()
