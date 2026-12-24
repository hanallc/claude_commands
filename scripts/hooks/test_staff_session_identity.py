"""A clear proves one exact process and changes only its current native session."""
from __future__ import annotations

from functools import cached_property
from dataclasses import dataclass

from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
import runpy
from pathlib import Path
from typing import Callable, cast, override
from unittest import mock
from uuid import uuid4

from scripts.hooks import staff_session_identity
from scripts.message import review_hold, sessions
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.statusline import adhoc_items
from scripts.herdr import herdr, herdr_types, pane_launch, pane_reader
from scripts.herdr.test_herdr import ClaudeForegroundSocket
from scripts.agents import pane_record, remote, stop_resume
from scripts.agents.launch_names import LaunchNames
from scripts.lib import models_registry
from scripts.maintenance import herdr_upkeep


@dataclass
class ClearWorkerFixture:
    runner: staff.StaffRow
    unit: staff.StaffRow
    worker: staff.StaffRow
    sibling: staff.StaffRow
    new_id: str
    environment: dict[str, str]
    payload: dict[str, object]
    launch: dict[str, object]
    panes: Path
    parked: Path


class StaffSessionIdentityTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.fixture

    @cached_property
    def fixture(self) -> ClearWorkerFixture:
        runner, unit, worker = self.tree()
        sibling = staff.ensure_worker(staff.native_id(fixture_runtime_id("sibling")), "test", unit.id)
        new_id = fixture_runtime_id("after-clear")
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p1",
                       "CLAUDE_CONFIG_DIR": os.environ["CLAUDE_CONFIG_DIR"]}
        payload: dict[str, object] = {
            "hook_event_name": "SessionStart", "source": "clear", "session_id": new_id,
            "cwd": str(self.root),
        }
        launch: dict[str, object] = dict(pane_launch.retained_launch(pane_record.launch(
            "w1:p1", worker.id, str(self.root), environment, ["claude"],
        ), staff.initial_snapshot()))
        worker = replace(worker, home=staff.SessionHome(Path(environment["CLAUDE_CONFIG_DIR"])))
        launch.update({"pid": os.getpid(), "proc_start": sessions.process_start(os.getpid())})
        panes = pane_record.record_path("agents")
        self.write_json(panes, {"w1:p1": launch})
        parked = self.root / "parked.toml"
        _ = parked.write_text('plan = "plan.md"\n')

        return ClearWorkerFixture(runner, unit, worker, sibling, new_id, environment, payload, launch, panes, parked)

    def handle(self) -> None:
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id)):
            _ = staff_session_identity.handle(self.fixture.payload, self.fixture.environment)

    def follow_thread(self, *, live_only: bool = True, payload: dict[str, object] | None = None,
                      mark: str = "", launch: dict[str, object] | None = None,
                      arguments: dict[int, list[str]] | None = None,
                      owner: staff.RecordedOwnership | None = None) -> staff.StaffRow:
        """Start a new Codex thread in the unit's pane. Return the unit row after it."""
        unit = self.fixture.unit
        document = cast(dict[str, list[dict[str, object]]], json.loads(self.staff_file.read_text()))
        saved = next(row for row in document["rows"] if row["id"] == unit.id)
        _ = saved.pop("owner_fence", None)
        saved.update((owner or staff.RecordedOwnership(1, "codex", remote.local_machine())).to_json())
        self.write_json(self.staff_file, document)
        self.write_json(self.fixture.panes, {"w1:p1": {
            **self.fixture.launch, "staff_id": unit.id, **(launch or {})}})
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p1",
                       **({"STAFF_ID": mark} if mark else {})}
        processes = arguments or {os.getpid(): ["codex", "--no-daemon"]}

        def process_arguments(pid: int) -> list[str]:
            return processes.get(pid, ["sh"])

        with (mock.patch.object(os, "getppid", return_value=next(iter(processes))),
              mock.patch.object(pane_record, "process_parent", return_value=os.getpid()),
              mock.patch.object(pane_record, "process_arguments", side_effect=process_arguments)):
            staff_session_identity.follow_codex_thread(
                {**self.fixture.payload, **(payload or {})}, environment, live_only=live_only)
        row = staff.local_snapshot().by_id(unit.id)
        assert row is not None
        return row

    def test_a_new_codex_thread_moves_the_row_of_the_launch_in_its_pane(self) -> None:
        self.assertEqual(self.follow_thread(mark=self.fixture.unit.id).current_session, self.fixture.new_id)

    def test_a_new_codex_thread_changes_nothing_during_a_program_change_or_for_a_claude_member(self) -> None:
        unit, host = self.fixture.unit, remote.local_machine()
        for name, owner in (("program change to Codex", staff.RecordedOwnership(3, "claude", host, fenced=True)),
                            ("program change from Codex", staff.RecordedOwnership(3, "codex", host, fenced=True)),
                            ("Claude member", staff.RecordedOwnership(3, "claude", host))):
            with self.subTest(case=name), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(self.follow_thread(owner=owner), replace(unit, ownership=owner))
                self.assertEqual(errors.getvalue(), "")

    def test_a_codex_thread_without_the_launch_proof_changes_no_row(self) -> None:
        unit, pid = self.fixture.unit, os.getpid()
        codex_unit = replace(unit, ownership=staff.RecordedOwnership(1, "codex", remote.local_machine()))
        cases: tuple[tuple[str, dict[str, object], str, dict[str, object], dict[int, list[str]]], ...] = (
            ("resume", {"source": "resume"}, "", {}, {}),
            ("subagent", {"agent_id": "child"}, "", {}, {}),
            ("other process", {}, "", {"pid": pid + 1}, {}),
            ("reused pid", {}, "", {"proc_start": "1"}, {}),
            ("ended launch", {}, "", {"ended": True}, {}),
            ("no Codex process", {}, "", {}, {pid: ["claude"]}),
            ("nested Codex", {}, "", {}, {pid + 1: ["codex", "exec"], pid: ["codex", "--no-daemon"]}),
            ("thread of another member", {"session_id": self.fixture.sibling.current_session}, "", {}, {}),
        )
        for name, payload, mark, launch, arguments in cases:
            with self.subTest(case=name):
                self.assertEqual(self.follow_thread(payload=payload, mark=mark, launch=launch, arguments=arguments),
                                 codex_unit)
        with self.subTest(case="STAFF_ID of another member"), self.assertRaisesRegex(staff.StaffRefused, "STAFF_ID"):
            _ = self.follow_thread(mark=self.fixture.sibling.id)
        self.assertEqual(staff.local_snapshot().by_id(unit.id), codex_unit)

    def record_start(self) -> None:
        hook = Path(staff_session_identity.__file__).with_name("session-start-pane-record.py")
        namespace = runpy.run_path(str(hook))
        record_start = cast(Callable[[], None], namespace["main"])
        pid = os.getpid()
        proof = ClaudeForegroundSocket(self.fixture.environment["HERDR_SESSION"],
                                      self.fixture.environment["HERDR_PANE_ID"], pid)
        with (mock.patch.dict(os.environ, self.fixture.environment),
              proof.installed(self.root / "clear-processes"),
              mock.patch("sys.stdin", io.StringIO(json.dumps(self.fixture.payload))),
              mock.patch.object(pane_record, "process_arguments", return_value=["claude"]),
              mock.patch.object(os, "getppid", return_value=pid),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id)):
            record_start()

    def copy_registry(self, row: staff.StaffRow, *, mock_panes: bool = True) -> Path:
        pane = self.fixture.environment["HERDR_PANE_ID"]
        self.write_json(self.fixture.panes, {pane: {**self.fixture.launch, "staff_id": row.id}})
        pid = os.getpid()
        proof = ClaudeForegroundSocket("agents", pane, pid)
        _ = self.enterContext(proof.installed(self.root / "copy-processes"))
        _ = self.enterContext(mock.patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"))
        if mock_panes:
            _ = self.enterContext(mock.patch.object(herdr.Herdr, "panes", return_value=[
                {"pane_id": pane, "session_id": row.current_session, "workspace_id": "w1"}]))
            _ = self.enterContext(mock.patch.object(herdr.Herdr, "pane_row", return_value={
                "pane_id": pane, "session_id": self.fixture.new_id}))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "retitle_row"))
        return self.session_record(self.fixture.new_id, row.name).rename(sessions.sessions_dir() / f"{pid}.json")

    def record_copy(self, path: Path, previous: str) -> None:
        record = cast(dict[str, object], json.loads(path.read_text()))
        record["formerNames"] = [{"name": "old label", "until": 1, "sessionId": previous}]
        self.write_json(path, record)

    def copied_unit(self) -> staff.StaffRow:
        row = self.fixture.unit
        self.record_copy(self.copy_registry(row), row.current_session)
        return replace(row, current_session=staff.native_id(self.fixture.new_id))

    def test_copy_repairs_the_former_pane_id_without_a_staff_write(self) -> None:
        row = self.copied_unit()
        with (mock.patch("time.time_ns", return_value=123456789),
              mock.patch.object(staff, "update_current_session") as update,
              mock.patch.object(herdr.Herdr, "run") as report,
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle):
            self.assertIs(staff_session_identity.rebind_copy(row), row)
        update.assert_not_called()
        report.assert_called_once_with("pane", "report-agent-session", "w1:p1", "--source", "herdr:claude",
                                       "--agent", "claude", "--agent-session-id", row.current_session,
                                       "--seq", "123456789", "--session-start-source", "resume")
        retitle.assert_called_once_with(row.id)

    def test_copy_repairs_a_stale_pane_when_history_only_names_the_current_session(self) -> None:
        row = replace(self.fixture.unit, current_session=staff.native_id(self.fixture.new_id))
        self.record_copy(self.copy_registry(row), row.current_session)
        with (mock.patch.object(staff, "update_current_session") as update,
              mock.patch.object(herdr.Herdr, "run") as report,
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle):
            self.assertIs(staff_session_identity.rebind_copy(
                row, reports={"w1:p1": self.fixture.unit.current_session}), row)
        update.assert_not_called()
        report.assert_called_once()
        retitle.assert_called_once_with(row.id)

    def test_copy_reads_the_updated_pane_in_an_observation_snapshot(self) -> None:
        previous = self.fixture.unit
        self.record_copy(self.copy_registry(previous, mock_panes=False), previous.current_session)
        row = replace(previous, current_session=staff.native_id(self.fixture.new_id))
        session_id = previous.current_session

        def run(*arguments: str) -> str:
            nonlocal session_id
            if arguments == ("pane", "list"):
                return json.dumps({"result": {"panes": [
                    {"pane_id": "w1:p1", "workspace_id": "w1", "session_id": session_id}]}})
            self.assertEqual(arguments[:3], ("pane", "report-agent-session", "w1:p1"))
            session_id = staff.native_id(arguments[arguments.index("--agent-session-id") + 1])
            return ""

        with (mock.patch.dict(os.environ, {"HERDR_BIN": "fixture-herdr"}),
              mock.patch.object(herdr.Herdr, "run", side_effect=run),
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle,
              redirect_stderr(io.StringIO()) as errors, herdr.observation_snapshot()):
            self.assertIs(staff_session_identity.rebind_copy(row), row)
        self.assertEqual(errors.getvalue(), "")
        retitle.assert_called_once_with(row.id)

    def test_copy_reports_a_silent_failure_once(self) -> None:
        row = self.copied_unit()
        with (mock.patch.object(herdr.Herdr, "run", return_value=""),
              mock.patch.object(herdr.Herdr, "pane_row", return_value={
                  "session_id": self.fixture.unit.current_session}) as read,
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle,
              redirect_stderr(io.StringIO()) as errors):
            self.assertIs(staff_session_identity.rebind_copy(row), row)
        read.assert_called_once_with("w1:p1")
        self.assertEqual(errors.getvalue().splitlines(), [
            f"{row.name}: Herdr copy repair failed: w1:p1 did not report the current session ID"])
        retitle.assert_not_called()

    def test_copy_leaves_current_and_missing_pane_ids_alone(self) -> None:
        row = self.copied_unit()
        with (mock.patch.object(staff, "update_current_session") as update,
              mock.patch.object(herdr.Herdr, "run") as report,
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle):
            for value in (row.current_session, None):
                self.assertIs(staff_session_identity.rebind_copy(row, reports={"w1:p1": value}), row)
        update.assert_not_called()
        report.assert_not_called()
        retitle.assert_not_called()

    def test_copy_requires_the_same_foreground_process_and_start_time(self) -> None:
        row = self.copied_unit()
        other = ClaudeForegroundSocket("agents", "w1:p1", os.getpid() + 1)
        with (mock.patch.object(staff, "update_current_session") as update,
              mock.patch.object(herdr.Herdr, "run") as report,
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle):
            with other.installed(self.root / "other-processes"):
                self.assertIs(staff_session_identity.rebind_copy(row), row)
            with mock.patch.object(sessions, "process_start", return_value="another start"):
                self.assertIs(staff_session_identity.rebind_copy(row), row)
        update.assert_not_called()
        report.assert_not_called()
        retitle.assert_not_called()

    def test_copy_reports_a_herdr_failure_once(self) -> None:
        row = self.copied_unit()
        with (mock.patch.object(herdr.Herdr, "run", side_effect=herdr_types.HerdrFailure("report\nfailed")),
              mock.patch.object(herdr.Herdr, "retitle_row") as retitle,
              redirect_stderr(io.StringIO()) as errors):
            self.assertIs(staff_session_identity.rebind_copy(row), row)
        self.assertEqual(errors.getvalue().splitlines(), [f"{row.name}: Herdr copy repair failed: report failed"])
        retitle.assert_not_called()

    def test_upkeep_recognizes_a_copied_producer_in_the_same_process(self) -> None:
        producer = fixture_member("producer", name="alpha", worktree=staff.PresentWorktree("natedev", self.root))
        row = staff.set_home(producer.id, staff.SessionHome(Path(self.fixture.environment["CLAUDE_CONFIG_DIR"])))
        path = self.copy_registry(row)
        self.record_copy(path, self.fixture.sibling.current_session)
        settings = models_registry.LaunchSettings("claude", "opus", "max", "")
        with (mock.patch.object(models_registry, "producer_launch_settings", return_value=settings),
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(herdr.Herdr, "run", return_value="") as report):
            self.assertFalse(herdr_upkeep._already_running(row))  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(staff.by_id(row.id), row)
            self.record_copy(path, row.current_session)
            self.assertTrue(herdr_upkeep._already_running(row))  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(staff.by_id(row.id), replace(row, current_session=staff.native_id(self.fixture.new_id)))
            report.assert_called_once_with("pane", "report-agent-session", "w1:p1", "--source", "herdr:claude",
                                           "--agent", "claude", "--agent-session-id", self.fixture.new_id,
                                           "--seq", mock.ANY, "--session-start-source", "resume")

    def test_resume_checks_the_copied_session_instead_of_starting_the_old_one(self) -> None:
        row = self.fixture.worker
        self.record_copy(self.copy_registry(row), row.current_session)
        client = herdr.Herdr("agents")
        up = stop_resume.ClaudeUp(self.fixture.new_id, "w1:p1", "claude3", pid=os.getpid())
        with (mock.patch.object(herdr.Herdr, "run", return_value=""),
              mock.patch.object(stop_resume, "_resume_once", return_value=up) as check):
            _ = stop_resume._resume_from_names(  # pyright: ignore[reportPrivateUsage]
                row.id, LaunchNames.read(), why="resume", to=None, requester="", keep_workers=True, client=client)
        check.assert_called_once_with(self.fixture.new_id, why="resume", to=None, requester="",
                                      names=LaunchNames.read(), keep_workers=True, client=client)

    def test_move_leaves_an_account_screen_without_a_copy_option_alone(self) -> None:
        with mock.patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"):
            client = herdr.Herdr("agents")
        up = stop_resume.ClaudeUp(self.fixture.worker.current_session, "w1:p1", "claude3")
        screen = "This session belongs to another account\n❯ Exit Claude Code\n  Change login"
        with (mock.patch.object(client, "run", return_value=screen) as read,
              mock.patch.object(client, "send_keys") as keys):
            self.assertEqual(stop_resume._continue_account_copy(client, up), up)  # pyright: ignore[reportPrivateUsage]
        read.assert_called_once_with("pane", "read", up.pane_id, "--source", "visible")
        keys.assert_not_called()

    def test_move_selects_copy_and_follows_the_new_conversation(self) -> None:
        row = staff.set_home(self.fixture.worker.id, staff.SessionHome(Path(self.fixture.environment["CLAUDE_CONFIG_DIR"])))
        path = self.copy_registry(row)
        client = herdr.Herdr("agents")
        up = stop_resume.ClaudeUp(row.current_session, "w1:p1", "claude3", pid=os.getpid())
        question = "This session belongs to another account"
        screen = f"""{question}
Started as    another account
Logged in as  <login>
❯ Exit Claude Code
  Change login
  Copy to <login> and continue
enter to confirm · esc to exit"""

        def copy(pane: str, *keys: str, target: str, expected_text: str) -> None:
            self.assertEqual((pane, target, expected_text), (up.pane_id, row.current_session, question))
            self.assertEqual(keys, ("down", "down", "enter"))
            self.record_copy(path, target)

        with (mock.patch.object(stop_resume, "resume", return_value=up) as resume,
              mock.patch.object(stop_resume, "_resume_liveness", return_value=sessions.LiveSessionProcess(os.getpid())),
              mock.patch.object(stop_resume, "_check_stay", return_value=""),
              mock.patch.object(herdr.Herdr, "run", return_value=screen),
              mock.patch.object(client, "send_keys", side_effect=copy) as keys):
            result = stop_resume._resume_move(  # pyright: ignore[reportPrivateUsage]
                up.session_id, up.account, "", "account move", 0.0, client, float("inf"))
        resume.assert_called_once()
        keys.assert_called_once()
        self.assertEqual(result, replace(up, session_id=self.fixture.new_id))
        self.assertEqual(staff.by_id(row.id), replace(row, current_session=staff.native_id(self.fixture.new_id)))

    def test_outer_staffed_clear_changes_only_staff_and_keeps_retained_launch_bytes(self) -> None:
        before = self.staff_file.read_bytes()
        launch = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        parked = self.fixture.parked.read_bytes()
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            self.record_start()
        write.assert_not_called()
        self.assertEqual(self.staff_file.read_bytes(), before.replace(
            f'"current_session": "{self.fixture.worker.current_session}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), launch)
        self.assertEqual(self.fixture.parked.read_bytes(), parked)
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))

        with self.subTest(owner="recorded showrunner"):
            prefix = f"i1716-{uuid4().hex[:8]}-1"
            host = remote.local_machine()
            row = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
            row = staff.set_home(row.id, staff.SessionHome(Path(self.fixture.environment["CLAUDE_CONFIG_DIR"])))
            owner = staff.publish_owner(row, row.current_session, "claude", host, started_at=datetime.now(timezone.utc))
            native = staff.native_id(fixture_runtime_id(f"{prefix}-clear"))
            self.fixture.new_id = native
            self.fixture.payload["session_id"] = native
            launch = pane_launch.retained_launch(pane_record.launch(
                "w1:p1", row.current_session, str(self.root), self.fixture.environment, ["claude"]),
                staff.initial_snapshot())
            started = sessions.process_start(os.getpid())
            assert started is not None
            launch.update(pid=os.getpid(), proc_start=started)
            self.write_json(self.fixture.panes, {"w1:p1": launch})
            before = self.fixture.panes.read_bytes()
            self.record_start()
            self.assertEqual(staff.by_id(row.id), replace(owner, current_session=native,
                ownership=staff.RecordedOwnership(2, "claude", host)))
            self.assertEqual(self.fixture.panes.read_bytes(), before)

        with self.subTest(pane_key="another process"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                retained = case.fixture.launch.copy()
                retained["pane_id"] = "w1:old"
                foreign = retained.copy()
                foreign.update(pane_id="w1:p1", staff_id=case.fixture.sibling.id,
                               pid=os.getpid() + 1, proc_start="another process")
                case.write_json(case.fixture.panes, {"w1:old": retained, "w1:p1": foreign})
                before = case.staff_file.read_bytes()
                launch = case.fixture.panes.read_bytes(), case.fixture.panes.stat().st_mtime_ns
                parked = case.fixture.parked.read_bytes()
                with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
                    case.record_start()
                write.assert_not_called()
                self.assertEqual(case.staff_file.read_bytes(), before.replace(
                    f'"current_session": "{case.fixture.worker.current_session}"'.encode(),
                    f'"current_session": "{case.fixture.new_id}"'.encode(), 1))
                self.assertEqual((case.fixture.panes.read_bytes(), case.fixture.panes.stat().st_mtime_ns), launch)
                self.assertEqual(case.fixture.parked.read_bytes(), parked)
                self.assertEqual(staff.by_id(case.fixture.worker.id), replace(
                    case.fixture.worker, current_session=staff.native_id(case.fixture.new_id)))
                self.assertEqual(staff.by_id(case.fixture.sibling.id), case.fixture.sibling)
            finally:
                case.doCleanups()

        with self.subTest(ancestor="nearer stale generation"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                hook_pid = os.getpid()
                claude_pid = hook_pid + 1
                retained = {**case.fixture.launch, "pid": claude_pid}
                stale = {**case.fixture.launch, "pid": hook_pid, "proc_start": "a previous hook process"}
                case.write_json(case.fixture.panes, {"w1:claude": retained, "w1:hook": stale})
                before = case.staff_file.read_bytes(), case.fixture.panes.read_bytes()
                started = sessions.process_start

                def process_start(pid: int) -> str | None:
                    return started(hook_pid) if pid == claude_pid else started(pid)

                with (mock.patch.object(pane_record, "process_parent", return_value=claude_pid),
                      mock.patch.object(sessions, "process_start", side_effect=process_start),
                      mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
                    case.record_start()
                write.assert_not_called()
                self.assertEqual(case.staff_file.read_bytes(), before[0].replace(
                    f'"current_session": "{case.fixture.worker.current_session}"'.encode(),
                    f'"current_session": "{case.fixture.new_id}"'.encode(), 1))
                self.assertEqual(case.fixture.panes.read_bytes(), before[1])
                self.assertEqual(staff.by_id(case.fixture.sibling.id), case.fixture.sibling)
            finally:
                case.doCleanups()

    def test_outer_clear_without_staff_row_records_new_native_launch_for_restart(self) -> None:
        self.forget_rows(self.fixture.worker.id)
        before = self.staff_file.read_bytes()
        self.record_start()
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(cast(pane_launch.NativePaneLaunch, launch)["session_id"], self.fixture.new_id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertIsNone(staff.by_current_session(self.fixture.new_id))
        self.assertEqual(pane_record.resume_launch(launch)["session_id"], self.fixture.new_id)

        with self.subTest(ancestor="stale generation without a staff row"):
            case = StaffSessionIdentityTests()
            case.setUp()
            try:
                case.forget_rows(case.fixture.worker.id)
                stale = {**case.fixture.launch, "proc_start": "a previous process with the same pid"}
                case.write_json(case.fixture.panes, {"w1:p1": stale})
                before = case.staff_file.read_bytes(), case.fixture.panes.read_bytes()
                with mock.patch.object(os, "getppid", return_value=os.getpid()):
                    self.assertIs(staff_session_identity.handle(case.fixture.payload, case.fixture.environment),
                                  staff_session_identity.ClearIdentityResult.UNSTAFFED)
                self.assertEqual((case.staff_file.read_bytes(), case.fixture.panes.read_bytes()), before)
            finally:
                case.doCleanups()

    def test_outer_owned_clear_io_failure_preserves_staff_and_old_launch(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch.object(staff, "update_current_session", side_effect=OSError("owner unreachable")),
              mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
            with self.assertRaisesRegex(OSError, "owner unreachable"):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_releases_the_old_hold_even_if_its_marker_cannot_be_written(self) -> None:
        from scripts.message.test_review_hold import held_release_inbox

        _ = self.enterContext(held_release_inbox(self.root))
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("clear-without-hold-marker"))
        _ = staff.update_current_session(owner, previous)
        hold = review_hold.LegacyReviewHoldKey(previous).state_path
        hold.parent.mkdir(parents=True)
        saved = json.dumps({"messages": [{"sender": "impl", "sent": 10, "text": "Report before clear."}]})
        _ = hold.write_text(saved, encoding="utf-8")
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": previous}),
              mock.patch("sys.argv", ["adhoc_items.py", "67"])):
            adhoc_items.main()

        from scripts.lib.atomic_file import write_text_atomic

        start = cast(Callable[[list[str]], None], getattr(review_hold, "_start_release"))
        release = mock.Mock()

        def record_release(command: list[str]) -> None:
            if "--unread" in command:
                with mock.patch.object(review_hold, "write_text_atomic", write_text_atomic):
                    start(command)
            else:
                release(command)

        with (mock.patch.object(review_hold, "write_text_atomic", side_effect=PermissionError("marker denied")),
              mock.patch.object(review_hold, "_start_release", record_release),
              redirect_stderr(io.StringIO()) as errors):
            self.record_start()

        current = staff.local_by_current_session(self.fixture.new_id)
        assert current is not None
        self.assertEqual(current.id, owner)
        self.assertEqual(adhoc_items.row(current.current_session), "67 adhoc items")
        release.assert_called_once()
        command = cast(list[str], release.call_args.args[0])
        self.assertEqual(command[2:], ["release-legacy-review", current.current_session,
                                      "--previous-session", previous])
        self.assertIn("marker denied", errors.getvalue())
        self.assertEqual(hold.read_text(encoding="utf-8"), saved)

    def test_clear_row_removed_during_publication_records_new_launch_without_adopting_another_row(self) -> None:
        remaining: list[bytes] = []

        def removed(old: staff.StaffId, new: staff.StaffId) -> staff.StaffRow:
            self.assertEqual((old, new), (self.fixture.worker.current_session, self.fixture.new_id))
            self.forget_rows(self.fixture.worker.id)
            remaining.append(self.staff_file.read_bytes())
            raise staff.StaffNotFound(old)

        with mock.patch.object(staff, "update_current_session", side_effect=removed):
            self.record_start()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(self.staff_file.read_bytes(), remaining[0])
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertIsNone(staff.by_current_session(self.fixture.new_id))
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(cast(pane_launch.NativePaneLaunch, launch)["session_id"], self.fixture.new_id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        self.assertEqual(pane_record.resume_launch(launch)["session_id"], self.fixture.new_id)

    def test_not_found_with_an_existing_owner_preserves_retry_evidence_instead_of_recording_a_new_launch(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch.object(staff, "update_current_session", side_effect=staff.StaffNotFound(self.fixture.worker.current_session)),
              mock.patch.object(pane_record, "write", wraps=pane_record.write) as write):
            with self.assertRaisesRegex(staff.StaffNotFound, "staff member not found: " + self.fixture.worker.current_session):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.record_start()
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))
        self.assertEqual(self.fixture.panes.read_bytes(), before[1])

    def test_session_end_clear_outside_herdr_or_without_row_is_silent_success(self) -> None:
        ending: dict[str, object] = {"hook_event_name": "SessionEnd", "reason": "clear",
                                     "session_id": self.fixture.worker.current_session}
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        for staffed in (True, False):
            if not staffed:
                self.forget_rows(self.fixture.worker.id)
                before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
            environment = {**self.fixture.environment, "HERDR_ENV": "0"} if staffed else self.fixture.environment
            with (self.subTest(staffed=staffed), mock.patch.dict(os.environ, environment),
                  mock.patch("sys.stdin", io.StringIO(json.dumps(ending))),
                  mock.patch.object(staff, "runtime_id", side_effect=AssertionError("unassigned clear read process")),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(staff_session_identity.main(), 0)
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_keeps_the_review_count_and_hold_under_the_staff_id(self) -> None:
        owner = self.fixture.worker.id
        previous = staff.native_id(fixture_runtime_id("before-review-clear"))
        _ = staff.update_current_session(owner, previous)
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": previous}),
              mock.patch("sys.argv", ["adhoc_items.py", "67"])):
            adhoc_items.main()
        key = review_hold.BatchRecipientKey(owner)
        report = review_hold.ReviewMessage("test", 10.0, "Report before clear.")
        with mock.patch.object(review_hold, "_run_timer", return_value=False):
            _ = review_hold.keep_producer_message(key, report, urgent=False)

        self.record_start()

        current = staff.local_by_current_session(self.fixture.new_id)
        assert current is not None
        self.assertEqual(current.id, owner)
        self.assertEqual(adhoc_items.row(current.current_session), "67 adhoc items")
        with review_hold.pause_lock(current.id):
            batch = review_hold.reserve_producer_batch(
                review_hold.BatchRecipientKey(current.id), 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(batch.messages, (report,))

    def test_clearing_a_worker_keeps_its_unit_and_same_folder_siblings_and_other_stores(self) -> None:
        staff_before = self.staff_file.read_bytes()
        before = self.fixture.panes.read_bytes(), self.fixture.parked.read_bytes()
        self.handle()
        self.assertIsNone(staff.by_current_session(self.fixture.worker.current_session))
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.runner.id), self.fixture.runner)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.parked.read_bytes()), before)
        self.assertEqual(self.staff_file.read_bytes(), staff_before.replace(
            f'"current_session": "{self.fixture.worker.current_session}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))


    def test_repeated_clear_publication_is_a_noop_and_does_not_rewrite_the_launch(self) -> None:
        self.handle()
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns, self.fixture.panes.read_bytes()
        self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns, self.fixture.panes.read_bytes()), before)

    def test_ordinary_clear_recording_runs_only_after_the_staff_handoff(self) -> None:
        before = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            self.record_start()
        expected = replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id))
        write.assert_not_called()
        self.assertEqual(staff.by_id(self.fixture.worker.id), expected)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), before)
        recorded = pane_record.read("agents")["w1:p1"]
        self.assertEqual(recorded.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(recorded.get("pid"), os.getpid())
        self.assertEqual(recorded.get("proc_start"), sessions.process_start(os.getpid()))

    def test_refused_clear_handoff_keeps_the_old_launch_observation_and_staff_graph(self) -> None:
        self.fixture.payload["session_id"] = fixture_runtime_id("unproved-hook-id")
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with mock.patch.object(pane_record, "write", wraps=pane_record.write) as write:
            with self.assertRaisesRegex(staff.StaffRefused, "registry identities differ"):
                self.record_start()
        write.assert_not_called()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.assertEqual(staff.by_id(self.fixture.worker.id), self.fixture.worker)

    def test_a_second_clear_uses_the_current_row_instead_of_reusing_the_original_launch_id(self) -> None:
        before = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        self.handle()
        previous = self.fixture.new_id
        self.record_start()
        recorded = pane_record.read("agents")["w1:p1"]
        self.assertEqual(recorded.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(recorded.get("pid"), os.getpid())
        self.fixture.new_id = fixture_runtime_id("second-clear")
        # The SessionEnd observation identifies the actual old id of this process.
        ending: dict[str, object] = {
            "hook_event_name": "SessionEnd", "reason": "clear", "session_id": previous,
        }
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=previous)):
            _ = staff_session_identity.handle(ending, self.fixture.environment)
        self.fixture.payload["session_id"] = self.fixture.new_id
        self.handle()
        self.assertIsNone(staff.by_current_session(previous))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.runner.id), self.fixture.runner)
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(self.fixture.worker, current_session=staff.StaffId(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), before)

    def test_clear_refuses_a_different_process_start_without_touching_staff_or_panes(self) -> None:
        self.fixture.launch["proc_start"] = "a previous process with the same pid"
        self.write_json(self.fixture.panes, {"w1:p1": self.fixture.launch})
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "process start"):
            self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_clear_refuses_an_unproved_registry_id_and_keeps_the_old_row(self) -> None:
        self.fixture.payload["session_id"] = fixture_runtime_id("unrelated-session")
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "registry identities differ"):
            self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
        self.assertEqual(staff.by_id(self.fixture.worker.id), self.fixture.worker)

    def test_failed_clear_hook_reports_one_reason_and_keeps_the_old_graph(self) -> None:
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(self.fixture.payload))),
              mock.patch.dict(os.environ, self.fixture.environment),
              mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=self.fixture.new_id),
              mock.patch.object(staff, "update_current_session", side_effect=staff.StaffRefused("write denied")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(staff_session_identity.main(), 2)
        self.assertEqual(errors.getvalue().splitlines(), ["staff identity: write denied"])
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)

    def test_compaction_between_clears_keeps_fixed_launch_owner_and_allows_the_next_handoff(self) -> None:
        self.record_start()
        previous = self.fixture.new_id
        after_first = self.staff_file.read_bytes()
        self.fixture.payload["source"] = "compact"
        self.record_start()
        self.assertEqual(self.staff_file.read_bytes(), after_first)
        launch = pane_record.read("agents")["w1:p1"]
        self.assertEqual(launch.get("staff_id"), self.fixture.worker.id)
        self.assertEqual(launch.get("pid"), os.getpid())
        self.assertEqual(launch.get("proc_start"), sessions.process_start(os.getpid()))
        retained = self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns
        ending: dict[str, object] = {"hook_event_name": "SessionEnd", "reason": "clear", "session_id": previous}
        with (mock.patch.object(os, "getppid", return_value=os.getpid()),
              mock.patch.object(staff, "runtime_id", return_value=previous)):
            self.assertEqual(staff_session_identity.handle(ending, self.fixture.environment),
                             staff_session_identity.ClearIdentityResult.STAFFED)
        self.fixture.new_id = fixture_runtime_id("clear-after-compaction")
        self.fixture.payload.update(source="clear", session_id=self.fixture.new_id)
        self.record_start()
        self.assertEqual(staff.by_id(self.fixture.worker.id), replace(
            self.fixture.worker, current_session=staff.native_id(self.fixture.new_id)))
        self.assertEqual(staff.by_id(self.fixture.unit.id), self.fixture.unit)
        self.assertEqual(staff.by_id(self.fixture.sibling.id), self.fixture.sibling)
        self.assertEqual((self.fixture.panes.read_bytes(), self.fixture.panes.stat().st_mtime_ns), retained)
        self.assertEqual(self.staff_file.read_bytes(), after_first.replace(
            f'"current_session": "{previous}"'.encode(),
            f'"current_session": "{self.fixture.new_id}"'.encode(), 1))

    def test_compaction_does_not_change_any_staff_or_launch_record(self) -> None:
        self.fixture.payload["source"] = "compact"
        before = self.staff_file.read_bytes(), self.fixture.panes.read_bytes()
        self.handle()
        self.assertEqual((self.staff_file.read_bytes(), self.fixture.panes.read_bytes()), before)
