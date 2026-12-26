"""Move one local conversation and preserve its session identity."""

from __future__ import annotations

from pathlib import Path


from scripts.production import staff, staff_sources
import io
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stderr, redirect_stdout
from typing import cast, override
from unittest.mock import patch


from scripts.whoami.note_file import note_name

from scripts.agents import inventory
from scripts.message import sessions
from scripts.production import showrunners
from scripts.production.staff_test_support import fixture_member, recorded_showrunner
from scripts.whoami import account
from scripts.whoami import agent_accounts
from scripts.accounts import accounts, moves, refusal_watch, refusals
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.accounts.move_test_support import FakeSessionMoves, MoveCall, write_claude_move_credentials
from scripts.agents import stop_resume, stop_results
from scripts.agents.test_restart import showrunner, top_level, unit
from scripts.agents.test_support import ShutdownTestCase
from scripts.agents.test_support import write_machine_config
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.groups_file_test_support import checked_groups_file

# Hang guard: natedev reached load 136 on 2026-10-29; scheduling delays are not failures.
HANG_GUARD_SECONDS = 300


class AccountMoveTests(ShutdownTestCase):
    root: Path = Path()
    moves: FakeSessionMoves = FakeSessionMoves()
    owner: inventory.Session = top_level("move-id", name="kept name")

    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.enterContext(scratch_accounts_config())
        write_machine_config(config)
        _ = write_config_fixture(config / "staff.conf", "producer_workspace=producers\n")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        notes = self.root / "notes"
        notes.mkdir()
        context = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "AGENT_NOTES_DIR": str(notes),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "registry"),
        })))
        del context
        _ = checked_groups_file(accounts.groups_file())
        _ = self.enterContext(patch.object(refusal_watch, "refusal_zone", return_value=timezone.utc))
        self.moves = FakeSessionMoves()
        _ = self.enterContext(patch.object(stop_resume, "move_sessions", side_effect=self.moves))
        (self.root / ".claude").mkdir()
        (self.root / "registry").mkdir()
        _ = (self.root / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "default@example.invalid"},
        }), encoding="utf-8")
        self.note("claude2", "default@example.invalid")
        self.named_account("claude2", "default@example.invalid")
        self.named_account("claude1", "current@example.invalid")
        self.named_account("claude3", "target@example.invalid")
        self.owner = top_level("move-id", name="kept name", host=inventory.HerdrHost(kind="herdr", herdr_session="kept-host", pane_id="w1:p1", presentation="detached"))
        self.owner["config_dir"] = str(accounts.account_dir("claude1"))
        _ = self.enterContext(patch.object(sessions, "live_sessions", side_effect=self.live_registry))
        _ = self.enterContext(patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(accounts.account_dir("claude1"))))
        _ = self.enterContext(patch.object(inventory, "inventory", side_effect=AssertionError("accounts must use the listing")))
        _ = self.enterContext(patch.object(inventory, "listing", side_effect=self.current_listing))
        _ = self.enterContext(patch("scripts.accounts.accounts._read_local_role_sessions",
                                    side_effect=self.listed_role_sessions))
        at = datetime.now(timezone.utc)
        _ = self.enterContext(patch.object(refusals, "stored_reading", return_value=refusals.FreshReading(
            refusals.ReadingWindow(80, refusals.NoResetKnown(), at), refusals.NoWindow(), "")))


    def listed_role_sessions(self, *_args: object, **_kwargs: object) -> accounts.LocalRoleSessions:
        members: list[accounts.LiveGroupMember] = []
        for session in inventory.listing():
            group = accounts.session_group(session)
            if group != "ungrouped":
                members.append(accounts.LiveGroupMember(session.session_id, session.name, group, session.config_dir))
        return self.role_sessions(*members)

    def role_sessions(self, *members: accounts.LiveGroupMember,
                      without_account: tuple[str, ...] = ()) -> accounts.LocalRoleSessions:
        groups: dict[accounts.ClaudeGroup, list[accounts.LiveGroupMember]] = {group: [] for group in accounts.CLAUDE_GROUPS}
        for member in members:
            groups[member.group].append(member)
        running = frozenset(without_account).union(member.session_id for member in members)
        return accounts.LocalRoleSessions({}, groups, (), (), (), False, running)

    @staticmethod
    def role_staff(identity: str, name: str, kind: staff.Kind) -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId(identity), kind, name, staff.STAFF_ROOT,
                              current_session=staff.StaffId(identity))

    def test_group_and_single_move_ignore_stale_shutdown_holds(self) -> None:
        for subject in ("units", "move-id"):
            with self.subTest(subject=subject):
                self.moves.calls.clear()
                listed = self.current_listing()[0]
                member = accounts.LiveGroupMember(listed.session_id, listed.name, "units", listed.config_dir)
                row = self.role_staff(member.session_id, member.name, "unit")
                with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch("scripts.accounts.accounts._read_local_role_sessions", return_value=self.role_sessions(member))):
                    result, output, error = self.cli(subject)
                self.assertEqual(result, 0, error)
                self.assertEqual(error, "")
                expected_name = "kept name" if subject == "units" else "move-id"
                self.assertIn(f"{expected_name}: Claude is up on claude3", output)
                self.assertEqual([call.session_id for call in self.moves.calls], ["move-id"])

    def test_target_preview_reads_usage_without_querying_holds(self) -> None:
        before = self.disk_state()
        result = accounts.check_move_target("claude3", datetime.now(timezone.utc), repair=False)
        self.assertIsInstance(result, accounts.MoveTargetReady)
        self.assertEqual(self.disk_state(), before)


    def listed(self, report: inventory.Inventory) -> list[inventory.ListedSession]:
        return [inventory.ListedSession(session_id=item["session_id"], pid=item["pid"],
            proc_start=item["proc_start"], name=item["name"], kind=item["kind"],
            config_dir=Path(item.get("config_dir", str(accounts.account_dir("claude1")))), login=report["login"],
            production=item["production"] if item["kind"] == "showrunner" else
                staff_sources.unit_parent(item["host"]["unit"]).name if item["host"]["kind"] == "unit" else "",
            doc=item["doc"] if item["kind"] == "showrunner" else
                staff_sources.unit_parent(item["host"]["unit"]).doc if item["host"]["kind"] == "unit" else "")
            for item in report["sessions"]]


    def current_listing(self, login: str | None = None, **options: object) -> list[inventory.ListedSession]:
        del login, options
        report = inventory.Inventory(machine="natedev", login="current@example.invalid", label="claude1",
            sessions=[self.owner], unattributed=[])
        owner = self.listed(report)[0]
        return [inventory.ListedSession(item["sessionId"], item["pid"], owner.proc_start,
            item["name"], owner.kind, owner.config_dir, owner.login, owner.production, owner.doc)
            for item in sessions.live_sessions()]


    def note(self, label: str, login: str) -> None:
        _ = (self.root / "notes" / note_name(label)).write_text(
            f"---\nlogin: {login}\n---\n", encoding="utf-8")


    def named_account(self, label: str, login: str) -> None:
        self.note(label, login)
        self.assertEqual(accounts.setup(label), [])
        _ = (accounts.account_dir(label) / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": login},
        }), encoding="utf-8")
        write_claude_move_credentials(accounts.account_dir(label))


    def live_registry(self) -> list[sessions.SessionRecord]:
        return [sessions.SessionRecord(pid=self.owner["pid"], sessionId=self.owner["session_id"],
            name=self.owner["name"], messagingSocketPath="", updatedAt=1, tmux="", formerNames=[])]


    def disk_state(self) -> dict[str, bytes | str]:
        return {str(path.relative_to(self.root)): str(path.readlink()) if path.is_symlink() else
                path.read_bytes() if path.is_file() else "directory"
                for path in self.root.rglob("*")}

    def disk_state_outside_moves(self) -> dict[str, bytes | str]:
        """Give the disk state without the Moves card records and the empty move lock files."""
        state = moves.store_file().parent.relative_to(self.root)
        records = str(state / "move-progress")
        return {path: value for path, value in self.disk_state().items()
                if not (path == records or path.startswith(records + "/")
                        or (value == "directory" and records.startswith(path + "/"))
                        or (path.startswith(f"{state}/move-") and path.endswith(".lock") and value == b""))}


    def cli(self, session: str = "move-id", target: str = "claude3") -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = accounts.main(["move", session, target])
        return result, output.getvalue(), error.getvalue()


    def refuses_without_change(self, cause: str, *, session: str = "move-id", target: str = "claude3") -> None:
        before = self.disk_state_outside_moves()
        environment = dict(os.environ)
        with (
            patch.object(subprocess, "run") as process,
            patch.object(os, "execvpe") as launch,
            patch.object(stop_resume, "move_sessions") as move,
        ):
            result, output, error = self.cli(session, target)
        self.assertNotEqual(result, 0)
        self.assertEqual(output, "")
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(cause, error)
        self.assertEqual(self.disk_state_outside_moves(), before)
        self.assertEqual(dict(os.environ), environment)
        process.assert_not_called()
        launch.assert_not_called()
        move.assert_not_called()


    def test_move_absent_from_live_registry_reaches_the_saved_tab_boundary(self) -> None:
        with (patch.object(sessions, "live_sessions", return_value=[]),
              patch.object(stop_resume, "move_sessions", return_value=[stop_resume.SessionNotFound("remote-only")]) as moved):
            status, output, error = self.cli(session="remote-only")
        self.assertEqual((status, output), (0, ""))
        self.assertEqual(error, "accounts: anomaly: remote-only: no saved session was found\n")
        moved.assert_called_once_with(["remote-only"], "claude3", why="finish account move", cause="by hand",
                                      source_accounts={}, user_command=True)

    def test_stopped_move_keeps_pending_outcome_then_rerun_reaches_resume(self) -> None:
        with (patch.object(inventory, "listing", return_value=[]),
              patch.object(stop_resume, "move_sessions", side_effect=[
                  [stop_resume.ResumePending("move-id", "claude3", "registry unreadable")],
                  [stop_resume.ClaudeUp("move-id", "w1:p1", "claude3")]]) as moved):
            status, output, error = self.cli()
            self.assertEqual((status, output), (1, ""))
            self.assertEqual(error, "move-id: stopped, resume pending on claude3: registry unreadable\n")
            self.assertNotIn("not moved", error)
            status, output, error = self.cli()
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(output, "move-id: Claude is up on claude3 in w1:p1 (0.0 s)\n")
        self.assertEqual(moved.call_count, 2)


    def test_group_preview_starts_in_a_fresh_process_without_prior_shutdown_imports(self) -> None:
        environment = {
            "HOME": str(self.root),
            "STAFF_FILE": os.environ["STAFF_FILE"],
            "PATH": os.defpath,
            "CONF_DIR": os.environ["CONF_DIR"],
            "AGENT_NOTES_DIR": str(self.root / "notes"),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "NOTIFIER_STATE_DIR": os.environ["NOTIFIER_STATE_DIR"],
            "NOTIFIER_SESSIONS_DIR": str(self.root / "registry"),
            "USER_ZONE": "UTC",
            # A set interpreter keeps scripts/lib/py from caching its choice under HOME.
            "CLAUDE_PYTHON": sys.executable,
        }
        before = self.disk_state()
        result = subprocess.run(
            [str(accounts.SCRIPTS / "lib" / "py"), str(accounts.SCRIPTS / "accounts" / "accounts.py"),
             "move", "showrunners", "claude3", "--dry-run"],
            env=environment, capture_output=True, text=True, check=False, timeout=HANG_GUARD_SECONDS,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("showrunners: would select claude3", result.stdout)
        self.assertIn("showrunners: no live session moves", result.stdout)
        self.assertEqual(self.disk_state(), before)


    def test_move_refuses_an_ambiguous_live_name_and_lists_both_ids_without_change(self) -> None:
        first = self.live_registry()[0]
        second = first.copy()
        second["sessionId"] = "second-id"
        second["pid"] = first["pid"] + 1
        with patch.object(sessions, "live_sessions", return_value=[first, second]):
            self.refuses_without_change("move-id, second-id", session="kept name")


    def test_move_to_its_current_login_is_an_idempotent_success(self) -> None:
        status, output, error = self.cli(target="claude1")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(len(output.splitlines()), 1)
        self.assertIn("kept name: already on claude1", output)


    def test_target_with_exhausted_window_and_credits_can_still_be_previewed(self) -> None:
        _ = write_config_fixture(accounts.accounts_config_file(), "claude_credit_accounts=claude3\n")
        at = datetime.now(timezone.utc)
        reading = refusals.FreshReading(refusals.ReadingWindow(0, refusals.NoResetKnown(), at),
            refusals.ReadingWindow(0, refusals.NoResetKnown(), at), "",
            claude_credits=agent_accounts.ClaudeCreditUsage(
                agent_accounts.ClaudeProviderCreditUse.ENABLED, balance_usd=5.0,
                credits_can_pay=agent_accounts.ClaudeCreditsCanPay.YES))
        output, error = io.StringIO(), io.StringIO()
        before = self.disk_state()
        with (patch.object(refusals, "stored_reading", return_value=reading),
              patch.object(subprocess, "run") as process, redirect_stdout(output), redirect_stderr(error)):
            result = accounts.main(["move", "move-id", "claude3", "--dry-run"])
        self.assertEqual((result, error.getvalue()), (0, ""))
        self.assertIn("move-id", output.getvalue())
        self.assertEqual(self.disk_state(), before)
        process.assert_not_called()


    def test_dry_run_changes_nothing_and_starts_no_move(self) -> None:
        before = self.disk_state()
        result = accounts.move("move-id", "claude3", dry_run=True)
        self.assertIsInstance(result, accounts.MoveDryRun)
        assert isinstance(result, accounts.MoveDryRun)
        self.assertIn("kept name: move-id · stop, then resume on claude3 (from claude1)", result.lines)
        self.assertEqual(self.moves.calls, [])
        self.assertEqual(self.disk_state(), before)

    def test_group_calls_move_once_per_off_target_member_across_source_accounts(self) -> None:
        members = [replace(self.current_listing()[0], session_id="first", kind="showrunner"),
                   replace(self.current_listing()[0], session_id="second", kind="showrunner", login="default@example.invalid", config_dir=self.root / ".claude2"),
                   replace(self.current_listing()[0], session_id="already", kind="showrunner", login="target@example.invalid", config_dir=self.root / ".claude3")]
        producer = accounts.LiveGroupMember("producer", "producer", "producers", self.root / ".claude2")
        runners = tuple(accounts.LiveGroupMember(member.session_id, member.name, "showrunners", member.config_dir)
                        for member in members)
        rows = tuple(self.role_staff(member.session_id, member.name, "showrunner") for member in runners)
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(rows)),
              patch.object(inventory, "listing", return_value=members),
              patch("scripts.accounts.accounts._read_local_role_sessions", return_value=self.role_sessions(*runners, producer)),
              patch.object(inventory, "showrunner_registrations", return_value=inventory.ShowrunnerRegistrations(()))):
            result = accounts.move_group("showrunners", "claude3", why="manual group move")
        self.assertIsInstance(result, accounts.GroupMoveStarted)
        self.assertEqual(self.moves.calls, [MoveCall(identity, "claude3", "manual group move") for identity in ("first", "second")])
        self.assertEqual(self.moves.batches, [["first", "second", "already"]])
        self.assertEqual(accounts.group_accounts().get("showrunners"), "claude3")
        assert isinstance(result, accounts.GroupMoveStarted)
        self.assertEqual(sum("Claude is up on" in line for line in result.stdout.splitlines()), 2)

        from scripts.agents import remote
        from scripts.lib.test_models_registry import write_registry

        for state in ("interrupted", "early exit after home write", "unreadable account", "unknown home",
                      "control paused", "control remote", "control codex"):
            with self.subTest(state=state):
                self.moves.calls.clear()
                identity = staff.StaffId("stopped-producer")
                row = staff.StaffRow(staff.StaffId("producer-row"), "producer", "producer-retry", staff.STAFF_ROOT,
                    current_session=identity, home=staff.HomeUnknown() if state == "unknown home" else staff.SessionHome(self.root / ".claude1"),
                    doc=staff.LiveDoc("mac" if state == "control remote" else "natedev", self.root / "plan.md"),
                    paused=staff.Paused("now", "user", "hold") if state == "control paused" else staff.Active())
                if state in ("early exit after home write", "unreadable account"):
                    row = fixture_member("producer", name=row.name, doc=row.doc)
                    identity = row.current_session
                    row = staff.set_home(row.id, staff.SessionHome(self.root / ".claude1"))
                if state == "unreadable account":
                    row = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
                    self.moves.failures[row.id] = "live process account is unreadable"
                family = "codex:gpt-test:high" if state == "control codex" else "claude:opus:max"
                _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {'roles': {'producer': family}})
                live = [accounts.LiveGroupMember(identity, row.name, "producers", self.root / ".claude1")] if state == "interrupted" else []
                move = self.moves.move
                def start(session: str, target: str, *, why: str) -> stop_resume.MoveResult:
                    nonlocal row
                    result = move(session, target, why=why)
                    if state == "early exit after home write" and len(self.moves.calls) == 1:
                        row = staff.set_home(row.id, staff.SessionHome(self.root / f".{target}"))
                        return stop_resume.ResumePending(session, target, "start confirmation failed")
                    return result
                def producer_roles(*_args: object, **_kwargs: object) -> accounts.LocalRoleSessions:
                    without_account = (identity,) if state == "unreadable account" else ()
                    return self.role_sessions(*live, without_account=without_account)

                with (patch.object(staff, "local_snapshot", side_effect=lambda: staff.StaffSnapshot((row,))),
                      patch.object(self.moves, "move", side_effect=start),
                      patch.object(remote, "other_machine", return_value="mac"),
                      patch("scripts.accounts.accounts._read_local_role_sessions",
                            side_effect=producer_roles)):
                    if state in ("interrupted", "early exit after home write"):
                        if state == "interrupted":
                            self.moves.failures[row.id] = "resume pending"
                        first = accounts.move_group("producers", "claude3", why="retry")
                        self.assertIsInstance(first, accounts.GroupMoveStartFailed)
                        self.assertEqual(accounts.group_accounts().get("producers"), "claude3")
                        if state == "early exit after home write":
                            self.assertEqual(row.home, staff.SessionHome(self.root / ".claude3"))
                        self.moves.failures.clear()
                        live.clear()
                    retry = accounts.move_group("producers", "claude3", why="retry")
                if state == "unreadable account":
                    self.assertIsInstance(retry, accounts.GroupMoveStartFailed)
                    assert isinstance(retry, accounts.GroupMoveStartFailed)
                    self.assertEqual(self.moves.calls, [MoveCall(row.id, "claude3", "retry")])
                    self.assertIn("live process account is unreadable", retry.stderr)
                    self.moves.failures.clear()
                    continue
                self.assertIsInstance(retry, accounts.GroupMoveStarted)
                assert isinstance(retry, accounts.GroupMoveStarted)
                expected = 2 if state in ("interrupted", "early exit after home write") else 1 if state == "unknown home" else 0
                self.assertEqual(self.moves.calls, [MoveCall(row.id, "claude3", "retry")] * expected)
                if state == "unknown home":
                    self.assertIn("saved account is unknown", retry.stdout)

    def test_move_sessions_continues_after_one_member_fails(self) -> None:
        base = self.current_listing()[0]
        members = [replace(base, session_id="failed"), replace(base, session_id="ok"), replace(base, session_id="worker", kind="worker")]
        self.moves.failures["failed"] = "stop refused"
        error = io.StringIO()
        with (redirect_stderr(error), patch.object(inventory, "listing", return_value=members),
              patch.object(stop_resume, "move_sessions", return_value=[
                  stop_resume.StopFailed("failed", "stop refused"), stop_resume.ClaudeUp("ok", "w1:p1", "claude3"),
                  stop_resume.ClaudeUp("worker", "w1:p1", "claude3"),
                  stop_resume.SessionNotFound("missing")]) as batch):
            outcomes = accounts.move_sessions(("failed", "ok", "worker", "missing"), "claude3", why="retry")
        batch.assert_called_once_with(["failed", "ok", "worker", "missing"], "claude3", why="retry", cause="by hand",
                                      source_accounts={"failed": "claude1", "ok": "claude1", "worker": "claude1"},
                                      user_command=False)
        self.assertEqual([accounts.move_result_line(item) for item in outcomes], [
            "failed: not moved: stop refused", "ok: Claude is up on claude3 in w1:p1 (0.0 s)",
            "worker: Claude is up on claude3 in w1:p1 (0.0 s)"])
        self.assertEqual(error.getvalue(), "accounts: anomaly: missing: no saved session was found\n")

    def test_the_short_reason_of_a_waiting_move_has_no_session_id_and_no_command(self) -> None:
        command = "agents move held claude2"
        for outcome, short in (
                (moves.MoveWaitingForRow("held", "another operation holds this row (pid 4711)", command),
                 "Another operation uses this session now."),
                (moves.MoveInProgress("held", "claude2", command), "A move to claude2 already runs."),
                (stop_results.ResumePending("held", "claude2", "The pane did not start."),
                 "The session stopped and waits to start on claude2."),
                (stop_results.WorkerKeptStopped("held", "The worker is paused and stays stopped. Run `agents resume held`", "claude2"),
                 "The worker is paused and stays stopped."),
                (accounts.SessionMoveRefused("held", "nothing to move"), "Nothing to move.")):
            with self.subTest(outcome=type(outcome).__name__):
                line = accounts.move_result_line(outcome)
                self.assertTrue(line.startswith("held: "), line)
                self.assertEqual(line.endswith(f"Run again: {command}"), isinstance(outcome, moves.MoveWaitingForRow | moves.MoveInProgress))
                self.assertEqual(accounts.move_result_short_reason(outcome), short)

    def test_the_short_reason_is_a_sentence_and_keeps_a_name(self) -> None:
        for reason, short in (
                ("session has several live processes", "Session has several live processes."),
                ("anomaly: the pane is gone", "Anomaly: the pane is gone."),
                (accounts.no_capacity_refusal("claude3", "opus"), "claude3: no capacity for opus."),
                ("codex1 has 0% left this week", "codex1 has 0% left this week."),
                ("morty: the pane changed", "morty: the pane changed."),
                ("w1:p1: the terminal changed", "w1:p1: the terminal changed."),
                ("git push timed out", "git push timed out."),
                ("accounts: claude2 has no sign-in on this machine; sign in first",
                 "claude2 has no sign-in on this machine; sign in first."),
                ("next: cannot read profile moves: timed out", "Cannot read profile moves: timed out."),
                ("The pane is busy.", "The pane is busy."),
                ("is the pane open?", "Is the pane open?"),
                ("the start waits…", "The start waits…"),
                ("", "")):
            with self.subTest(reason=reason):
                refused = accounts.SessionMoveRefused("held", reason)
                self.assertEqual(accounts.move_result_short_reason(refused), short)
                self.assertEqual(accounts.move_reason_sentence(reason), short)
                self.assertEqual(accounts.move_reason_sentence(short), short)
                self.assertEqual(accounts.move_result_line(refused), f"held: not moved: {reason}")

    def test_group_preview_and_empty_selection_do_not_move(self) -> None:
        with patch("scripts.accounts.accounts._read_local_role_sessions", return_value=self.role_sessions()):
            preview = accounts.move_group("units", "claude3", dry_run=True)
            self.assertIsInstance(preview, accounts.GroupMoveDryRun)
            self.assertFalse(accounts.groups_file().exists())
            result = accounts.move_group("units", "claude3")
        self.assertIsInstance(result, accounts.GroupMoveStarted)
        self.assertEqual(accounts.group_accounts().get("units"), "claude3")
        self.assertEqual(self.moves.calls, [])

    def showrunner_inventory(self) -> inventory.Inventory:
        first = showrunner("sr-one", host=inventory.HerdrHost(kind="herdr", herdr_session="first-pane", pane_id="w1:p1", presentation="detached"))
        first["config_dir"] = str(accounts.account_dir("claude1"))
        first["name"] = "first showrunner"
        first["cwd"] = "/tmp/first workspace"
        first["doc"] = "/tmp/first production.md"
        first["model"] = inventory.ModelName(kind="model", name="opus")
        second = showrunner("sr-two", host=inventory.HerdrHost(kind="herdr", herdr_session="second-pane", pane_id="w1:p1", presentation="detached"))
        second["config_dir"] = str(accounts.account_dir("claude1"))
        second["name"] = "second showrunner"
        second["cwd"] = "/tmp/second workspace"
        second["doc"] = "/tmp/second production.md"
        second["model"] = inventory.ModelName(kind="model", name="sonnet")
        return inventory.Inventory(machine="natedev", login="current@example.invalid", label="claude1",
            sessions=[first, unit("unit-id"), second, top_level("ordinary-id")], unattributed=[])


    def batch_registry(self, report: inventory.Inventory) -> list[sessions.SessionRecord]:
        return [sessions.SessionRecord(pid=owner["pid"], sessionId=owner["session_id"],
            name=owner["name"], messagingSocketPath="", updatedAt=1, tmux="", formerNames=[])
            for owner in report["sessions"]]


    def batch_cli(self, *, target: str = "claude3", dry_run: bool = False) -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        arguments = ["move", "showrunners", target]
        if dry_run:
            arguments.append("--dry-run")
        report = self.showrunner_inventory()
        rows = tuple(self.role_staff(owner["session_id"], owner["name"], "showrunner")
                     for owner in report["sessions"] if owner["kind"] == "showrunner")
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(rows)),
              patch.object(sessions, "live_sessions", return_value=self.batch_registry(report)),
              patch.object(account, "account_of", return_value=account.Account("claude", report["login"], report["label"])),
              redirect_stdout(output), redirect_stderr(error)):
            result = accounts.main(arguments)
        return result, output.getvalue(), error.getvalue()


    def batch_refuses_without_change(self, cause: str, *, target: str = "claude3") -> None:
        before = self.disk_state()
        with (
            patch.object(inventory, "listing", return_value=self.listed(self.showrunner_inventory())),
            patch.object(subprocess, "run") as process,
            patch.object(os, "execvpe") as launch,
        ):
            result, output, error = self.batch_cli(target=target)
        self.assertNotEqual(result, 0)
        self.assertEqual(output, "")
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(cause, error)
        self.assertEqual(self.disk_state(), before)
        process.assert_not_called()
        launch.assert_not_called()


    def test_group_move_without_live_members_sets_next_launch_account(self) -> None:
        report = self.showrunner_inventory()
        report["sessions"] = [unit("unit-id"), top_level("ordinary-id")]
        with patch.object(inventory, "listing", return_value=self.listed(report)), patch.object(subprocess, "run") as process:
            result, _, error = self.batch_cli()
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(accounts.group_accounts().get("showrunners"), "claude3")
        process.assert_not_called()


    def test_group_move_to_current_account_sets_group_without_shutdown(self) -> None:
        with (patch.object(inventory, "listing", return_value=self.listed(self.showrunner_inventory())),
              patch.object(subprocess, "run") as process):
            result, _, error = self.batch_cli(target="claude1")
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(accounts.group_accounts().get("showrunners"), "claude1")
        process.assert_not_called()


    def test_exhausted_target_refuses_group_and_single_moves_before_any_write(self) -> None:
        at = datetime.now(timezone.utc)
        empty = refusals.FreshReading(refusals.ReadingWindow(0,
            refusals.KnownReset(at + timedelta(days=1)), at), refusals.NoWindow(), "")
        for group in (False, True):
            for has_room in (False, True):
                with self.subTest(group=group, has_room=has_room):
                    def reading(_tool: str, login: str, _now: datetime, *_age: timedelta) -> refusals.FreshReading:
                        if not has_room or login == "target@example.invalid":
                            return empty
                        days = 2 if login == "default@example.invalid" else 3
                        return refusals.FreshReading(refusals.ReadingWindow(50,
                            refusals.KnownReset(at + timedelta(days=days)), at), refusals.NoWindow(), "")

                    before = self.disk_state_outside_moves()
                    with (patch.object(refusals, "stored_reading", side_effect=reading),
                          patch.object(refusals, "stored_reading_with_age", side_effect=reading),
                          patch.object(subprocess, "run") as process):
                        result, output, error = self.batch_cli() if group else self.cli()
                    self.assertNotEqual(result, 0)
                    self.assertIn("claude3 is out of usage", output + error)
                    self.assertIn("weekly 0% left", output + error)
                    self.assertIn("resets", output + error)
                    if has_room:
                        self.assertIn("; claude2 has room", output + error)
                    else:
                        self.assertIn("; no claude account has room; the earliest reset is", output + error)
                    self.assertNotIn("pick", output + error)
                    self.assertEqual(self.disk_state_outside_moves(), before)
                    self.assertIn("claude3", [progress.target for progress in moves.read_move_progress()])
                    process.assert_not_called()


    def test_stale_target_reading_is_named_in_preview_and_run(self) -> None:
        at = datetime.now(timezone.utc) - timedelta(minutes=25)
        stale = refusals.StaleReading(refusals.ReadingWindow(0, refusals.NoResetKnown(), at))
        for dry_run in (True, False):
            with (self.subTest(dry_run=dry_run),
                  patch.object(refusals, "stored_reading", return_value=stale),
                  patch.object(inventory, "listing", return_value=[]),
                  patch.object(subprocess, "run") as process):
                before = self.disk_state()
                result, output, error = self.batch_cli(dry_run=dry_run)
                self.assertEqual((result, error), (0, ""))
                self.assertIn("no fresh usage reading for claude3 (last ", output)
                self.assertIn("ago)", output)
                if dry_run:
                    self.assertEqual(self.disk_state(), before)
                process.assert_not_called()


    def test_preview_reports_absent_registration_target_from_one_timer_read_without_sockets(self) -> None:
        doc = self.root / "missing-production.md"
        owner = recorded_showrunner("missing", doc)
        runner = Path(os.environ["NOTIFIER_STATE_DIR"]) / f"showrunner-{owner.id}"
        runner.mkdir(parents=True)
        _ = doc.write_text("- **User zone:** America/New_York\n", encoding="utf-8")
        _ = (runner / "conf").write_text(
            f"TARGET=session:absent-session\nCHECK=zsh /opt/production_check.sh {owner.id}\n", encoding="utf-8")
        with (patch.object(inventory, "listing", return_value=[]),
              patch.object(inventory, "_conf", wraps=getattr(inventory, "_conf")) as checked,
              patch.object(showrunners, "socket_for", side_effect=AssertionError("preview resolved a socket")),
              patch.object(showrunners, "registered_showrunners", side_effect=AssertionError("preview resolved showrunners")),
              patch.object(inventory, "inventory", side_effect=AssertionError("registration check inventories"))):
            result, output, error = self.batch_cli(dry_run=True)
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(checked.call_count, 1, "preview must reuse registration discovery")
        self.assertIn("missing: no session runs under the id its update timer names", output)
        self.assertIn("~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py", output)
        self.assertIn("in any Claude session on", output)
        self.assertIn("--production missing", output)


    def test_group_move_dry_run_prints_members_and_target_without_change(self) -> None:
        report = self.showrunner_inventory()
        before = self.disk_state()
        with patch.object(inventory, "listing", return_value=self.listed(report)), patch.object(subprocess, "run") as process:
            result, output, error = self.batch_cli(dry_run=True)
        self.assertEqual((result, error), (0, ""))
        self.assertIn("showrunners: would select claude3", output)
        self.assertIn("first showrunner:", output)
        self.assertIn("second showrunner:", output)
        self.assertNotIn("unit-id", output)
        self.assertNotIn("ordinary-id", output)
        self.assertEqual(self.disk_state(), before)
        process.assert_not_called()
