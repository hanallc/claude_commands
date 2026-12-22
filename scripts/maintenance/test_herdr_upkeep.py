"""Upkeep restores producers, preserves due state, and stops a hung worker."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from dataclasses import dataclass
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from typing import Literal, cast, override
from unittest.mock import Mock, call, patch

from scripts.accounts import accounts
from scripts.agents import member_launch, pane_record, remote, restart, shutdown, shutdown_record, stop_resume, test_stop_resume, worker_lifecycle
from scripts.maintenance import herdr_upkeep as job
from scripts.hooks import staff_session_identity
from scripts.herdr import herdr, detection_rules, herdr_types, pane_end
from scripts.herdr.test_detection_rules import REMOTE
from scripts.lib import operation_deadline
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import repeat_guard, session_send, sessions
from scripts.message.codex_test_support import write_codex_account
from scripts.production import duty_alert, gate, showrunners, staff, the_list
from scripts.production.staff_test_support import duty_holder_fixture, fixture_member, isolated_staff_file, private_publication_peer
from scripts.whoami import account


@dataclass
class ProducerRestoreClock:
    elapsed: float
    interval_time: float = 0

    def monotonic(self) -> float:
        return self.elapsed

    def time(self) -> float:
        return self.interval_time

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds


class UpkeepTests(unittest.TestCase):
    root: Path = Path()
    scheduled_starts: list[timedelta] = []

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root),
            "SHOWRUNNER_STATE_DIR": str(self.root / "showrunner"),
            "GATE_STATE_DIR": str(self.root / "merge-gate"),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "CONF_DIR": str(self.root)}))
        _ = write_config_fixture(self.root / "shutdown.conf")
        # The real start makes a systemd user unit that reads live state.
        self.scheduled_starts = []
        _ = self.enterContext(patch.object(the_list, "start_scheduled_job", side_effect=self.scheduled_starts.append))
        self.write_cadence(120, TEST_HANG_GUARD_SECS)

    def write_cadence(self, interval: float, timeout: float) -> None:
        config = Path(os.environ["CONF_DIR"]) / "herdr_upkeep.conf"
        _ = write_config_fixture(config, f"job.interval_seconds={interval}\njob.timeout_seconds={timeout}\n")

    def test_runtime_interval_skips_completed_work_without_changing_state(self) -> None:
        script = self.root / "worker.py"
        _ = script.write_text("from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n")
        with patch.object(job, "__file__", str(script)):
            self.assertEqual(job.run_job(), 0)
        completed = self.root / "herdr-upkeep/completed"
        before = completed.read_bytes(), completed.stat().st_mtime_ns
        script.with_suffix(".ran").unlink()
        with patch.object(job, "__file__", str(script)):
            self.assertEqual(job.run_job(), 0)
        self.assertFalse(script.with_suffix(".ran").exists())
        self.assertEqual((completed.read_bytes(), completed.stat().st_mtime_ns), before)
        self.write_cadence(0.001, TEST_HANG_GUARD_SECS)
        time.sleep(0.002)
        with patch.object(job, "__file__", str(script)):
            self.assertEqual(job.run_job(), 0)
        self.assertTrue(script.with_suffix(".ran").exists())

    def test_hung_worker_is_killed_and_remains_due_for_retry(self) -> None:
        self.write_cadence(120, 0.2)
        script = self.root / "worker.py"
        _ = script.write_text("import signal\nsignal.pause()\n")
        started = time.monotonic()
        with patch.object(job, "__file__", str(script)):
            self.assertEqual(job.run_job(), 124)
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse((self.root / "herdr-upkeep/completed").exists())
        self.write_cadence(120, TEST_HANG_GUARD_SECS)
        _ = script.write_text("pass\n")
        with patch.object(job, "__file__", str(script)):
            self.assertEqual(job.run_job(), 0)

    def test_copy_check_reads_the_panes_once_and_checks_only_stale_units_and_showrunners(self) -> None:
        parent = staff.ReportsTo(staff.StaffId("parent"))
        members: tuple[tuple[str, staff.Kind], ...] = (
            ("alpha", "unit"), ("beta", "unit"), ("gamma", "unit"),
            ("director", "showrunner"), ("producer", "producer"), ("worker", "worker"))
        rows = tuple(staff.StaffRow(staff.StaffId(name), kind, name, parent, current_session=staff.StaffId(name))
                     for name, kind in members)
        launches = {row.name: {"staff_id": row.id, "pane_id": row.name, "written_at": "2026-12-20"} for row in rows}
        reports = {row.name: f"old-{row.name}" for row in rows}
        reports["beta"] = "beta"
        panes = [{"pane_id": pane, "session_id": value} for pane, value in reports.items()]
        read_panes = Mock(return_value=panes)
        with (patch.object(pane_record, "read_strict", return_value=launches) as read,
              patch.object(herdr, "Herdr", return_value=Mock(panes=read_panes)),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(rows)),
              patch.object(staff_session_identity, "rebind_copy") as repair):
            self.assertEqual(job._copy_panes("agents"), (launches, reports))  # pyright: ignore[reportPrivateUsage]
        read.assert_called_once_with("agents")
        read_panes.assert_called_once_with()
        self.assertEqual(repair.call_args_list, [
            call(row, entries={row.name: launches[row.name]}, reports=reports) for row in (rows[0], rows[2], rows[3])])

    def test_layout_and_rule_refresh_share_the_current_running_sessions(self) -> None:
        current = herdr.SessionEntry(name="shared", running=True, default=False,
            session_dir="/tmp/shared", socket_path="/tmp/shared.sock")
        with (patch.object(herdr, "live_sessions", return_value=[current]),
              patch.object(herdr, "restore_server"),
              isolated_staff_file(self.root / "staff.json", {}),
              patch.object(herdr, "save_shared_layout") as layout,
              patch.object(detection_rules, "refresh") as rules):
            job.upkeep()
        layout.assert_called_once_with({"shared"})
        rules.assert_called_once_with({"shared"}, herdr.reload_agent_rules)
        self.assertEqual(self.scheduled_starts, [timedelta(seconds=120)])

    def test_rules_notice_follows_the_download_and_retries_a_failed_send(self) -> None:
        holder = duty_holder_fixture(staff.Duty.UNIT_ANOMALIES)
        for name in ("send", "postmaster", "codex_daemon", "send_repeat_guard"):
            _ = write_config_fixture(self.root / f"{name}.conf")
        limits = repeat_guard.configuration()
        assert isinstance(limits, repeat_guard.Limits), limits
        state = repeat_guard.SenderState("herdr-upkeep", "fixture", 0)
        sender = self.root / "sender.py"
        _ = sender.write_text(r"""
import json, sys
from pathlib import Path
with Path(__file__).with_suffix(".calls").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
if Path(__file__).with_suffix(".fail").is_file():
    sys.exit("sender unavailable\ntry later")
print("SENT: fixture")
""")
        with (patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")}),
              staff.supplied_snapshot(staff.StaffSnapshot((holder,))),
              patch.object(session_send, "SEND_SCRIPT", sender),
              patch.object(herdr, "restore_server"), patch.object(herdr, "refresh_pane_shell", return_value=""),
              patch.object(herdr, "live_sessions", return_value=[]), patch.object(herdr, "save_shared_layout"),
              patch.object(pane_end, "sweep", return_value=[]),
              patch.object(accounts, "producer_upkeep_members", return_value=()) as producers,
              patch.object(gate, "check_nightly_assignments")):
            remote = detection_rules.remote_path()
            remote.parent.mkdir(parents=True)
            _ = remote.write_text(REMOTE)
            job.upkeep()
            target = detection_rules.override_path()
            receipt = target.with_suffix(".loaded")
            before = target.read_bytes()
            loaded = receipt.read_bytes()
            changed = REMOTE.replace("❯", ">")
            other = changed + "\n# new download\n"
            keys: dict[str, str] = {}
            for label, download, fail in (("first", changed, False), ("same", changed, False),
                                          ("changed", other, True), ("retry", other, False),
                                          ("third", changed + "\n# third download\n", False)):
                with self.subTest(label=label):
                    _ = remote.write_text(download)
                    failure = sender.with_suffix(".fail")
                    if fail:
                        failure.touch()
                    else:
                        failure.unlink(missing_ok=True)
                    with redirect_stderr(io.StringIO()) as errors:
                        job.upkeep()
                    calls = sender.with_suffix(".calls").read_text().splitlines()
                    self.assertEqual(target.read_bytes(), before)
                    self.assertEqual(receipt.read_bytes(), loaded)
                    self.assertEqual(len(self.scheduled_starts), len(calls) + 1)
                    self.assertIn("kept the old override", errors.getvalue())
                    self.assertEqual(len(errors.getvalue().splitlines()), 2 if fail else 1, errors.getvalue())
                    self.assertEqual("sender unavailable try later" in errors.getvalue(), fail)
                    args = cast(list[str], json.loads(calls[-1]))
                    self.assertEqual(args[args.index("--to") + 1], f"staff:{holder.id}")
                    self.assertNotIn("--urgent", args)
                    self.assertIn("--once-per-key", args)
                    text = args[args.index("--text") + 1]
                    self.assertIn("live_prompt_box changed its prompt-line match", text)
                    self.assertIn("permission dialog still shows as blocked", text)
                    self.assertIn("scripts/herdr/detection_rules.py", text)
                    key = args[args.index("--key") + 1]
                    self.assertIn("download " + key.split(":")[-1][:12], text)
                    if download in keys:
                        self.assertEqual(key, keys[download])
                    else:
                        self.assertNotIn(key, keys.values())
                        keys[download] = key
                        attempt = repeat_guard.Attempt(state.sender, holder.id, text, state.host, time.time())
                        self.assertFalse(repeat_guard.transition(state, attempt, limits).held)

            log = sender.with_suffix(".calls")
            previous = log.read_bytes()
            clock = ProducerRestoreClock(0)

            def use_remaining_time() -> tuple[()]:
                clock.advance(operation_deadline.remaining())
                return ()

            with self.subTest(label="no time after producers"), patch.object(job, "time", clock), \
                    patch.object(operation_deadline, "time", clock), redirect_stderr(io.StringIO()) as errors:
                producers.side_effect = use_remaining_time
                job.upkeep()
                producers.side_effect = None
                self.assertEqual(log.read_bytes(), previous)
                self.assertEqual(len(errors.getvalue().splitlines()), 2)
                self.assertIn("deadline passed", errors.getvalue())
            with self.subTest(label="one platform"), patch.object(duty_alert, "recipient", side_effect=StopIteration), \
                    redirect_stderr(io.StringIO()) as errors:
                job.upkeep()
                self.assertEqual(log.read_bytes(), previous)
                self.assertIn("no other platform", errors.getvalue())
            with self.subTest(label="no override"), patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "new")}), \
                    redirect_stderr(io.StringIO()) as errors:
                _ = remote.write_text(changed + "\n# first installation\n")
                job.upkeep()
                self.assertIn("no local override", errors.getvalue())
                args = cast(list[str], json.loads(log.read_text().splitlines()[-1]))
                text = args[args.index("--text") + 1]
                self.assertIn("Herdr has no rules of ours", text)
                self.assertIn("permission dialog may not show as blocked", text)
                self.assertNotIn("still uses the old rules", text)

    def test_nightly_check_runs_last_and_retries_all_due_alerts_when_the_owner_returns(self) -> None:
        _ = write_config_fixture(self.root / "gate.conf", "nightly_result_push=off\nnightly_assign_minutes=30\n")
        state = self.root / "merge-gate"
        main = state / "main-red"
        main.mkdir(parents=True)
        finished = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        for number in range(26):
            gate.save_main_red(main, gate.MainRedResult(f"main-{number}", "example/test_case.py",
                "commit", "tree", "commit", finished, "quiet", ()))
        steps = Mock()
        with (patch.object(herdr, "restore_server") as restore,
              patch.object(herdr, "refresh_pane_shell", return_value=""),
              patch.object(herdr, "live_sessions", return_value=[]),
              patch.object(herdr, "save_shared_layout") as scan,
              patch.object(detection_rules, "refresh") as rules,
              patch.object(accounts, "producer_upkeep_members", return_value=()) as producers,
              patch.object(showrunners, "registered_showrunners",
                           return_value=showrunners.ShowrunnerDiscovery()) as lookup,
              patch.object(showrunners, "send_to_address",
                  return_value=showrunners.NoticeDelivery(("told quiet",))) as send,
              redirect_stdout(io.StringIO()) as output):
            for name, action in (("restore", restore), ("scan", scan), ("rules", rules),
                                 ("producers", producers), ("lookup", lookup)):
                steps.attach_mock(action, name)
            job.upkeep()
            lookup.assert_called_once_with()
            send.assert_not_called()
            self.assertEqual([action[0] for action in steps.mock_calls],
                             ["restore", "scan", "rules", "producers", "lookup"])
            self.assertEqual(output.getvalue().count("quiet is not running"), 1)
            self.assertEqual(sum(isinstance(gate.read_main_red(path).alerted, gate.NightlyAlertUnsent)
                                 for path in main.glob("*.json")), 26)

            lookup.return_value = showrunners.ShowrunnerDiscovery([
                showrunners.Showrunner(name="quiet", session="quiet", socket="/fixture.sock",
                                         address="session:quiet", zone="", doc="")])
            job.upkeep()
        self.assertEqual(lookup.call_args_list, [call(), call()])
        self.assertEqual(send.call_count, 26)
        self.assertEqual({args.args[1] for args in send.call_args_list},
                         {f"main-red-unassigned:main-{number}" for number in range(26)})
        self.assertEqual(sum(isinstance(gate.read_main_red(path).alerted, gate.NightlyAlertSent)
                             for path in main.glob("*.json")), 26)

    def test_restore_failure_runs_the_nightly_check_and_fails_the_job(self) -> None:
        with (patch.object(herdr, "restore_server", side_effect=OSError("restore failed")) as restore,
              patch.object(gate, "check_nightly_assignments") as check,
              patch.object(sys, "argv", ["herdr_upkeep.py", "--work"]),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(job.main(), 1)
        restore.assert_called_once()
        check.assert_called_once_with()
        self.assertIn("herdr-upkeep: restore failed", errors.getvalue())

    def test_upkeep_skips_rows_during_live_restart(self) -> None:
        with (shutdown_record.active_operation(), patch.object(herdr, "restore_server") as restore,
              patch.object(accounts, "producer_upkeep_members") as members,
              patch.object(stop_resume, "resume") as resume):
            job.upkeep()
        restore.assert_not_called()
        members.assert_not_called()
        resume.assert_not_called()

    def test_operator_stop_blocks_upkeep_until_restart(self) -> None:
        case = test_stop_resume.StopResumeTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.write_cadence(120, 60)
        row = fixture_member("producer", name="alpha", worktree=staff.PresentWorktree("natedev", case.root))
        case.client.rows.clear()
        pane_record.save("agents", {})
        resumed = stop_resume.ClaudeUp(str(row.current_session), "fixture-pane", "claude3")
        with (patch.dict(os.environ, {"USER_ZONE": "UTC"}),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "other_machine", return_value="mac"),
              patch.object(gate, "check_nightly_assignments"),
              patch.object(herdr, "restore_server"), patch.object(herdr, "live_sessions", return_value=[]),
              patch.object(herdr, "save_shared_layout"), patch.object(detection_rules, "refresh"),
              patch.object(restart, "live_rows", return_value=restart.CompleteLiveRows([row])),
              patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped(str(row.current_session), 123)),
              patch.object(stop_resume, "_resume_once", return_value=resumed) as recover,
              patch.object(restart, "start_row", return_value=resumed.pane_id) as start,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["stop", "--all"]), 0)
            self.assertEqual(shutdown_record.read(), [row.id])
            job.upkeep()
            recover.assert_not_called()
            start.assert_not_called()
            notice = "herdr-upkeep: alpha: stopped on purpose; agents resume brings it back"
            self.assertEqual(errors.getvalue().splitlines().count(notice), 1)

            self.assertEqual(shutdown.main(["restart"]), 0)
            start.assert_called_once()
            self.assertEqual(shutdown_record.read(), [])
            job.upkeep()
            recover.assert_called_once()
            self.assertEqual(errors.getvalue().splitlines().count(notice), 1)

            self.assertEqual(shutdown.main(["stop", row.name]), 0)
            job.upkeep()
            recover.assert_called_once()
            self.assertEqual(errors.getvalue().splitlines().count(notice), 2)

    def test_producer_restore_retries_failures_and_keeps_live_sessions(self) -> None:
        case = test_stop_resume.StopResumeTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        write_codex_account(case.root / ".codex1", case.root / "notes", "codex1")
        _ = case.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = case.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        self.write_cadence(120, 60)
        pane_record.save("agents", {})
        case.client.rows.clear()
        machine = remote.local_machine()
        other = "mac" if machine == "natedev" else "natedev"
        folders = {name: case.root / name for name in
                   ("alpha", "paused", "remote", "failed", "exited", "omega")}
        for folder in folders.values():
            folder.mkdir()
        # The staff record orders rows by id. The id of "omega" puts a row that starts after the exited row.
        with private_publication_peer(case.root):
            rows = {name: fixture_member("producer", name=name,
                        worktree=staff.PresentWorktree(other if name == "remote" else machine, folder))
                    for name, folder in folders.items()}
        _ = staff.set_hold(str(rows["paused"].id), staff.Paused("now", "user", "keep stopped"))
        _ = staff.set_hold(str(rows["exited"].id), staff.Exited("now", "user", "keep stopped"))
        _ = write_registry(case.root / "configuration/models.conf", {'roles': {'producer': 'claude:opus:max'}})
        ready = False
        restores: list[str] = []
        attempts: list[str] = []
        start_deadlines: list[float] = []
        launches: dict[str, tuple[Literal["claude", "codex"], str, dict[str, str]]] = {}
        fail = True
        slow = False
        # Use an integer origin to keep deadline arithmetic exact.
        clock = ProducerRestoreClock(0)
        outside_clock_reads = 0

        def restore(name: str, timeout_ms: int, *, session_kind: herdr.SecuritySession
                    ) -> herdr.ServerCreated | herdr.ServerAdopted:
            nonlocal ready
            del session_kind
            for read_clock in (time.monotonic,) * outside_clock_reads:
                _ = read_clock()
            self.assertGreater(timeout_ms, 0)
            restores.append(name)
            result = herdr.ServerAdopted() if ready else herdr.ServerCreated()
            ready = True
            return result

        def prepare(identity: str, cwd: str, environment: dict[str, str],
                    removals: frozenset[str]) -> herdr.PreparedAgentEnvironment:
            del identity, removals
            self.assertTrue(ready)
            return herdr.PreparedAgentEnvironment(Path(cwd), environment)

        def launch(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                   prepared: herdr.PreparedAgentEnvironment, kind: Literal["claude", "codex"], arguments: list[str],
                   opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                   reported_unknown: str = "", codex: herdr.CodexConversations | herdr.CodexLaunchRead = herdr.CodexLaunchRead.CURRENT,
                   client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW,
                   configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff =
                   member_launch.LAUNCH_WITHOUT_STAFF,
                   ) -> herdr.AgentLaunched:
            del opening, reported_unknown, codex, client, configured
            self.assertTrue(ready)
            self.assertIsInstance(destination, herdr.NewTab)
            self.assertGreater(timeout_ms, 0)
            self.assertLessEqual(timeout_ms, 20_000)
            row = rows[agent]
            self.assertIn(row.current_session, arguments)
            attempts.append(agent)
            self.assertLessEqual(operation_deadline.remaining(), 20)
            start_deadlines.append(clock.monotonic() + operation_deadline.remaining())
            if slow:
                clock.advance(operation_deadline.remaining())
                operation_deadline.check()
            if agent == "failed" and fail:
                raise herdr_types.HerdrFailure("fixture start failed")
            pane = f"w1:p{len(launches) + 1}"
            launches[row.current_session] = kind, pane, prepared.env
            case.client.rows.append({"pane_id": pane, "terminal_id": pane + "-terminal",
                "tab_id": pane + "-tab", "label": agent, "workspace_id": "w1",
                "agent_session": {"kind": "id", "value": row.current_session}})
            entry = pane_record.launch(pane, str(row.id), str(prepared.directory), prepared.env,
                                       [kind, *arguments], kind=kind)
            entry["producer_binding"] = True
            saved = pane_record.read(session)
            saved[pane] = entry
            pane_record.save(session, saved)
            return herdr.AgentLaunched(pane, herdr.PromptSubmissionNotRequired())

        def conversation(identity: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
            del kind
            return (herdr.LiveConversation(launches[identity][0], (456,)) if identity in launches
                    else herdr.StoppedConversation())

        def select(role: str) -> accounts.NamedAccount | accounts.CodexWorkersAccount:
            return (accounts.CodexWorkersAccount("codex1", case.root / ".codex1") if role == "workers"
                    else accounts.NamedAccount("claude3", case.root / ".claude3"))

        def live(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            launch = launches.get(identity)
            if launch is not None and launch[0] == "claude":
                return sessions.LiveSessionProcess(456)
            return sessions.SessionNotLive()

        with (patch.object(job, "time", clock),
              patch.object(operation_deadline, "time", clock),
              patch.object(worker_lifecycle, "time", clock),
              patch.object(staff, "time", clock),
              patch.object(herdr, "restore_server", side_effect=restore),
              patch.object(herdr, "prepare_session_environment", side_effect=prepare),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch),
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(pane_record, "save", test_stop_resume.SAVE_PANE_RECORD),
              patch.object(accounts, "role_account", side_effect=select),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(case.root / ".codex1")),
              patch.object(accounts, "codex_home_label", return_value="codex1"),
              patch.object(case, "live", side_effect=live),
              patch.object(case.client, "save_layout"), patch.object(detection_rules, "refresh"),
              redirect_stderr(io.StringIO()) as errors):
            with shutdown_record.active_operation():
                shutdown_record.save([str(rows["alpha"].id)])
            self.assertEqual(shutdown_record.read(), [str(rows["alpha"].id)])
            job.upkeep()
            self.assertEqual(shutdown_record.read(), [])
            self.assertEqual(set(launches), {rows[name].current_session for name in ("alpha", "omega")})
            self.assertEqual(attempts.count("failed"), 1)
            self.assertEqual(errors.getvalue().count("fixture start failed"), 1)
            self.assertEqual(errors.getvalue().splitlines().count(
                "herdr-upkeep: exited: stopped on purpose; agents resume brings it back"), 1)
            self.assertEqual(launches[rows["alpha"].current_session][2]["CLAUDE_CONFIG_DIR"], str(case.root / ".claude3"))
            self.assertEqual(launches[rows["omega"].current_session][2]["CLAUDE_CONFIG_DIR"], str(case.root / ".claude3"))
            before = dict(launches)
            _ = errors.truncate(0)
            _ = errors.seek(0)
            fail = False
            job.upkeep()
            self.assertEqual(attempts.count("failed"), 2)
            self.assertEqual(attempts.count("alpha"), 1)
            self.assertEqual(attempts.count("omega"), 1)
            self.assertEqual(set(launches), {*before, rows["failed"].current_session})
            _ = errors.truncate(0)
            _ = errors.seek(0)
            for name in ("alpha", "failed", "omega"):
                _ = staff.set_home(rows[name].id, staff.SessionHome(case.root / ".claude3"))
            with (patch.object(staff, "row_operation", wraps=staff.row_operation) as lock,
                  patch.object(case.client, "scan_row_panes", wraps=case.client.scan_row_panes) as scan):
                job.upkeep()
                lock.assert_not_called()
                scan.assert_not_called()
            self.assertEqual(attempts.count("omega"), 1)
            self.assertEqual(restores, ["agents"] * 3)

            with self.subTest(case="held producer row"):
                with accounts.settings_report_scope():
                    busy = next(row for row in accounts.producer_upkeep_members() if row.name != "exited")
                launches.clear()
                attempts.clear()
                case.client.rows.clear()
                pane_record.save("agents", {})
                _ = errors.truncate(0)
                _ = errors.seek(0)
                with (staff.row_operation(str(busy.id)),
                      patch.dict(os.environ, {f"STAFF_ROW_FD_{busy.id}": ""})):
                    job.upkeep()
                self.assertEqual(set(launches),
                    {rows[name].current_session for name in ("alpha", "failed", "omega")} - {busy.current_session})
                self.assertEqual(errors.getvalue().count(f"{busy.name}: another operation holds this row"), 1)
                _ = errors.truncate(0)
                _ = errors.seek(0)
                job.upkeep()
                self.assertEqual(set(attempts), {"alpha", "failed", "omega"})
                self.assertEqual(attempts.count(busy.name), 1)
                self.assertNotIn("another operation holds this row", errors.getvalue())

            slow = True
            for budget, expected, outside_clock_reads in ((60, 3, 0), (15, 1, 0), (20, 1, 0), (60, 3, 1000)):
                with self.subTest(budget=budget, outside_clock_reads=outside_clock_reads):
                    clock.interval_time = 0
                    self.write_cadence(120, budget)
                    launches.clear()
                    attempts.clear()
                    case.client.rows.clear()
                    pane_record.save("agents", {})
                    _ = errors.truncate(0)
                    _ = errors.seek(0)
                    job.upkeep()
                    self.assertEqual(len(attempts), expected)
                    self.assertEqual(len(set(attempts)), expected)
                    self.assertLessEqual(set(attempts), {"alpha", "failed", "omega"})
                    self.assertEqual(launches, {})
                    self.assertEqual(errors.getvalue().count("deadline passed"), expected)
                    self.assertEqual("producer budget ended" in errors.getvalue(), budget < 60)
                    with self.subTest(case="rotation across intervals"):
                        served = set(attempts)
                        for at in (120, 240):
                            attempts.clear()
                            clock.interval_time = at
                            job.upkeep()
                            served.update(attempts)
                        self.assertEqual(served, {"alpha", "failed", "omega"})

            with self.subTest(case="parent deadline after worker startup"):
                self.write_cadence(120, 60)
                worker = case.root / "deadline_worker.py"
                _ = worker.write_text("import os\nfrom pathlib import Path\n"
                    + "_ = Path(__file__).with_suffix('.deadline').write_text(os.environ.get('HERDR_UPKEEP_DEADLINE', ''))\n")
                parent_started = clock.monotonic()
                with patch.object(job, "__file__", str(worker)):
                    self.assertEqual(job.run_job(), 0)
                inherited_deadline = worker.with_suffix(".deadline").read_text()
                parent_deadline = float(inherited_deadline)
                self.assertLessEqual(parent_deadline, parent_started + 60)
                clock.advance(parent_deadline - 5 - clock.monotonic())
                slow = False
                launches.clear()
                attempts.clear()
                start_deadlines.clear()
                case.client.rows.clear()
                pane_record.save("agents", {})
                with patch.dict(os.environ, {"HERDR_UPKEEP_DEADLINE": inherited_deadline}):
                    job.upkeep()
                self.assertEqual(set(attempts), {"alpha", "failed", "omega"})
                self.assertLessEqual(max(start_deadlines), parent_deadline)
