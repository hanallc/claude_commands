"""Quota alerts: configuration, reminders and storage."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import socket
import subprocess
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from collections.abc import Generator
from threading import Event
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Literal, cast
from unittest import mock

from scripts.lib import conf, models_registry, registry_rows, waiting_rows
from scripts.lib.test_models_registry import write_registry
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert, quota_state
from scripts.direct import progress_history
from scripts.herdr import herdr
from scripts.herdr import worker_panes
from scripts.production import codex_hard_stop, showrunners, staff
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process
from scripts.production.staff_test_support import fixture_member, fixture_session, fixture_worker
from scripts.whoami import agent_accounts
from scripts.whoami.agent_accounts import Quota, Report
from scripts.whoami import usage_store
from scripts.whoami.agent_notes import local_reset
from scripts.whoami.quota_alert import registry_assignments
from scripts.accounts import accounts, moves, next_moves, refusals, role_map
from scripts.agents import set_model
from scripts.message import send_budget
from scripts.message.send_result import SEND_ABSENT_EXIT, SEND_CLOSED_EXIT
from scripts.notify import review
from scripts.notify.push_texts import RenderedPush
from scripts.notify.user_action import NoActionRequired
from scripts.whoami.quota_alert_test_support import Notes, REAL_RECIPIENTS, REAL_TELL_USER, REGISTRY as REGISTRY, running
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.process_stop import ProcessLifetime
from scripts.lint.memory_test_support import write_config_fixture

setUpModule = support.setUpModule
REAL_EDIT_REGISTRY = quota_alert.edit_registry


class WeeklyZeroHardStopTests(support.CodexZeroEpisodeFixture):
    def assert_quota_state_unlocked(self) -> None:
        with quota_alert.STATE.with_name(f".{quota_alert.STATE.name}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_weekly_zero_with_credits_off_reads_only_the_empty_process_table(self) -> None:
        _ = self.note(1, "off")
        read_table = codex_hard_stop._scan_account  # pyright: ignore[reportPrivateUsage]

        def read_private_table(home: codex_hard_stop.AccountDirectory, root: Path) -> codex_hard_stop.AccountProcessScan:
            self.assertNotEqual(root.resolve(), Path("/proc"))
            self.assertEqual(list(root.iterdir()), [])
            return read_table(home, root)

        home = self.root / ".codex1"
        parent = fixture_member("showrunner", name="legacy-parent")
        worker = fixture_worker("legacy-worker", parent.id, backend=staff.CodexBackend(home))
        target = codex_hard_stop.WorkerCleanupTarget(
            worker=worker.id, session=worker.current_session, run="/fixture/run", open_pass="legacy-pass")
        for legacy_cleanup in (False, True):
            with self.subTest(legacy_cleanup=legacy_cleanup):
                quota_alert.STATE.unlink(missing_ok=True)
                self.broadcasts.account_cleanups.clear()
                if legacy_cleanup:
                    with quota_alert.state_file() as state:
                        state["weekly_zero_stop_cleanups"] = {"legacy": quota_alert.WeeklyZeroStopCleanup(
                            home=str(home), workers=[target], awaiting_exit=[{"pid": 34001, "start": "34001"}])}
                with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
                      mock.patch.object(codex_hard_stop, "_scan_account", side_effect=read_private_table) as read):
                    _ = self.alert()
                read.assert_called_once()
                if not legacy_cleanup:
                    self.assertEqual(self.broadcasts.account_cleanups, [])
                    continue
                self.assertEqual(self.broadcasts.account_cleanups, [(home, "legacy")])
                self.broadcasts.finish_account_cleanups()
                with quota_alert.state_file() as state:
                    request = state.get("weekly_zero_stop_cleanups", {})["legacy"]
                    self.assertEqual(request["workers"], [target])
                    self.assertTrue(request.get("completed"))

    def test_weekly_zero_reports_one_summary_for_unverified_processes(self) -> None:
        _ = self.note(1, "off")
        with isolated_hard_stop() as proc:
            account = b"CODEX_HOME=" + os.fsencode(self.root / ".codex1")
            for pid in (34001, 34002):
                environ = write_process(proc, pid, 1, b"/opt/codex", account)
                environ.unlink()
                environ.mkdir()
            output = StringIO()
            with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
                  redirect_stdout(output)):
                _ = self.alert()

        summary = [line for line in output.getvalue().splitlines() if line.startswith("quota-alert: codex1:")]
        self.assertEqual(len(summary), 1)
        self.assertRegex(summary[0], r"^quota-alert: codex1: 2 unverified processes \(first pid 3400[12]\); skipped\.$")
        self.assertNotIn("sent SIGKILL", output.getvalue())

    def test_weekly_zero_stops_the_same_login_on_the_mac(self) -> None:
        _ = self.note(1, "off")
        requests: list[codex_hard_stop.MacCodexStopRequest] = []

        def mac(arguments: tuple[str, ...], *, machine: str, lease: role_map.RequestChannelLease) -> str:
            self.assertEqual(machine, "mac")
            self.assertGreater(lease.seconds, 0)
            action, payload = arguments
            self.assertEqual(action, "codex-stop-local")
            requests.append(codex_hard_stop.MacCodexStopRequest.decode(payload))
            return '{"killed":[41],"failures":[],"awaiting_exit":[],"unverified":[]}'

        output = StringIO()
        with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
              mock.patch.object(role_map, "ssh_role_map", side_effect=mac),
              mock.patch.object(codex_hard_stop, "stop_live", return_value=codex_hard_stop.HardStopReport((), ())),
              redirect_stdout(output)):
            _ = self.alert()
        login = agent_accounts.codex_email_on_disk(self.root / ".codex1")
        self.assertEqual([(request.weekly_zero.tool, request.weekly_zero.login) for request in requests],
                         [("Codex", login)])
        self.assertIn("codex1 on mac", output.getvalue())

    def test_a_failed_mac_stop_with_a_stale_reading_is_tried_again(self) -> None:
        _ = self.note(1, "off")
        replies: list[str | None] = [None, '{"killed":[41],"failures":[],"awaiting_exit":[],"unverified":[]}']
        calls: list[str] = []
        stored_reading = refusals.stored_reading

        def mac(arguments: tuple[str, ...], *, machine: str, lease: role_map.RequestChannelLease) -> str:
            del arguments, machine, lease
            reply = replies.pop(0)
            calls.append("mac")
            if reply is None:
                raise role_map.RemoteCommandRefused("fixture: Mac refused")
            return reply

        def stale(tool: Literal["claude", "codex"], login: str, now: datetime) -> refusals.StaleReading | refusals.NoReading:
            reading = stored_reading(tool, login, now)
            if isinstance(reading, refusals.FreshReading):
                return refusals.StaleReading(reading.weekly, reading.five_hour)
            return refusals.NoReading()

        def tracked() -> list[str]:
            with quota_alert.state_file() as state:
                return list(state.get("weekly_zero_stop_accounts", {}))

        with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
              mock.patch.object(role_map, "ssh_role_map", side_effect=mac),
              mock.patch.object(codex_hard_stop, "stop_live", return_value=codex_hard_stop.HardStopReport((), ())),
              redirect_stdout(StringIO())):
            _ = self.alert()
            self.assertEqual((calls, tracked()), (["mac"], [str(self.root / ".codex1")]))
            with mock.patch.object(refusals, "stored_reading", side_effect=stale):
                _ = self.alert()
                self.assertEqual((calls, tracked()), (["mac", "mac"], []))
                _ = self.alert()
        self.assertEqual(calls, ["mac", "mac"])

    def test_weekly_zero_stop_rechecks_time_and_usage_after_the_state_lock(self) -> None:
        _ = self.note(1, "off")
        state_file = quota_alert.state_file
        reset = self.readings(self.now).checked_homes[0].report.weekly_reset
        assert reset is not None
        for change in ("weekly reset", "recovered usage"):
            with self.subTest(change=change):
                quota_alert.STATE.unlink(missing_ok=True)
                usage_store.store_file().unlink(missing_ok=True)
                clock = reset - timedelta(seconds=2)
                readings = self.readings(clock)

                @contextmanager
                def lock_state(*, stop_on_mode_entry: bool = True) -> Generator[quota_alert.State]:
                    nonlocal clock
                    with state_file(stop_on_mode_entry=stop_on_mode_entry) as state:
                        if not stop_on_mode_entry:
                            clock += timedelta(seconds=2 if change == "weekly reset" else 1)
                            if change == "recovered usage":
                                recovered = self.readings(clock, left=50).checked_homes[0].report
                                usage_store.save([recovered], clock)
                        yield state

                with (mock.patch.object(quota_alert, "_utc_now", side_effect=lambda: clock),
                      mock.patch.object(quota_alert, "state_file", side_effect=lock_state),
                      mock.patch.object(codex_hard_stop, "stop_live", wraps=codex_hard_stop.stop_live) as stop):
                    _ = quota_alert.alert([], codex_readings=readings)

                stop.assert_not_called()

    def test_weekly_zero_kills_all_accounts_before_owner_lookup_with_the_state_unlocked(self) -> None:
        first, second = self.root / ".codex1", self.root / ".codex"
        for number in (1, 2):
            _ = self.note(number, "off")
        parent = fixture_member("showrunner", name="owner-lookup-parent")
        workers = {home: fixture_worker(f"cleanup-worker-{index}", parent.id, backend=staff.CodexBackend(home))
                   for index, home in enumerate((first, second), start=1)}
        homes = {34001: first, 34002: second}
        killed: list[Path] = []
        looked_up: list[Path] = []

        def stop_live(home: Path, *, before_signal: codex_hard_stop.AccountCleanupStep,
                      after_signals: codex_hard_stop.AccountSignalStep
                      ) -> codex_hard_stop.HardStopReport:
            pid = next(pid for pid, owner in homes.items() if owner == home)
            lifetime = ProcessLifetime(pid, str(pid))
            member = codex_hard_stop.AccountProcess(lifetime, "/opt/codex", ("/opt/codex",))
            matches = (codex_hard_stop.CodexTreeProcess(member, lifetime),)
            before_signal(matches)
            self.assertEqual(looked_up, [])
            killed.append(home)
            after_signals((lifetime,))
            return codex_hard_stop.HardStopReport((pid,), ())

        def native_process(pid: int, kind: str) -> herdr.NativeAgentProcess:
            self.assertEqual(kind, "codex")
            home = homes[pid]
            self.assertCountEqual(killed, homes.values())
            self.assert_quota_state_unlocked()
            looked_up.append(home)
            if home == first:
                raise ValueError("fixture cannot prove the first process owner")
            return herdr.NativeAgentProcess(herdr.PaneSessionReport(workers[home].current_session), str(pid), {})

        with (mock.patch.dict(os.environ, {"ROSTER_RUN_ROOT": str(self.root / "runs"), "RUN_DIR": ""}),
              mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(worker_panes, "parent_run_roots", return_value=()),
              mock.patch.object(codex_hard_stop, "stop_live", side_effect=stop_live),
              mock.patch.object(herdr, "native_process", side_effect=native_process)):
            _ = self.alert()

        self.assertCountEqual(looked_up, homes.values())
        self.assertEqual([home for home, _ in self.broadcasts.account_cleanups], [second])
        with quota_alert.state_file() as state:
            request = next(item for item in state.get("weekly_zero_stop_cleanups", {}).values()
                           if item["home"] == str(first))
            self.assertEqual(request.get("unreadable_owner"), {"pid": 34001, "start": "34001"})
            self.assertEqual(request["workers"], [])
            token = self.broadcasts.account_cleanups[0][1]
            target, = state.get("weekly_zero_stop_cleanups", {})[token]["workers"]
            self.assertEqual(target["worker"], workers[second].id)
            self.assertTrue(target.get("killed"))

    def write_rollout_descriptor(self, proc: Path, pid: int, home: Path, session: str) -> None:
        entry = proc / str(pid)
        (entry / "fd").mkdir()
        (entry / "fdinfo").mkdir()
        rollout = home / "sessions/2026/11/29" / f"rollout-2026-11-29T12-00-00-{session}.jsonl"
        (entry / "fd/4").symlink_to(rollout)
        _ = (entry / "fdinfo/4").write_text("flags:\t02102001\n")

    def test_exhausted_accounts_retry_stops_and_record_each_new_cleanup(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "ROSTER_RUN_ROOT": str(self.root / "runs"), "RUN_DIR": "",
        })))
        _ = self.enterContext(mock.patch.object(worker_panes, "parent_run_roots", return_value=()))
        account_home = self.root / ".codex1"
        parent = fixture_member("showrunner", name="cleanup-parent")
        worker = fixture_worker("cleanup-worker", parent.id, backend=staff.CodexBackend(account_home))
        _ = fixture_worker("other-worker", parent.id, backend=staff.CodexBackend(self.root / ".codex"))
        run = worker_panes.worker_run(worker)
        target = codex_hard_stop.WorkerCleanupTarget(worker=worker.id, session=worker.current_session,
            run=str(run), open_pass="active-pass", director=parent.id, worker_name=worker.name)
        killed_target = target.copy()
        killed_target["killed"] = True
        scope = f"--setenv={codex_hard_stop.CLEANUP_HOME_ENV}={account_home}"
        launch = self.broadcasts.record_command

        def edit_fixture_assignments(editor: str, *arguments: str) -> None:
            if editor == "agents_set_all_assignments":
                family, = arguments
                rows = dict.fromkeys(quota_alert.registry_assignments(), family)
            elif editor == "agents_set_assignment":
                key, family = arguments
                rows = {key: family}
            else:
                self.fail(f"unexpected registry editor: {editor}")
            _ = write_registry(conf.path("models"), {"assignments": rows}, update=True)

        for left, credits, spare, queued, stops, moves_started, exit_delayed, cleanup_failed in (
            (1, "off", 0, False, 0, 0, False, ""),
            (0, "on", 0, False, 0, 0, False, ""),
            (0, "off", 50, False, 1, 1, False, ""),
            (0, "off", 50, True, 1, 0, False, ""),
            (0, "off", 0, False, 1, 0, False, ""),
            (0, "off", 0, False, 1, 0, True, ""),
            (0, "off", 0, False, 1, 0, False, "leader exits on signal"),
            (0, "off", 0, False, 1, 0, False, "daemon exits on signal"),
            (0, "off", 0, False, 1, 0, False, "pass ID changes after signal"),
            (0, "off", 0, False, 1, 0, False, "cleanup exit 1"),
            (0, "off", 0, False, 1, 0, False, "exhausted"),
            (0, "off", 0, False, 1, 0, False, "recovered"),
            (0, "off", 0, False, 1, 0, False, "another kill"),
            (0, "off", 0, False, 1, 0, False, "busy worker"),
            (0, "off", 0, False, 1, 0, False, "unreadable lock"),
            (0, "off", 0, False, 1, 0, False, "interrupted"),
            (0, "off", 0, False, 1, 0, False, "interrupted after signal"),
            (0, "off", 0, False, 1, 0, False, "owner proved on retry"),
            (0, "off", 0, False, 1, 0, False, "same leader signalled again"),
            (0, "off", 0, False, 1, 0, False, "unreadable transcript"),
            (0, "off", 0, False, 1, 0, False, "unreadable pass"),
            (0, "off", 0, False, 1, 0, False, "owner lookup timeout"),
            (0, "off", 0, False, 1, 0, False, "owner lookup recovers after credits return"),
            (0, "off", 0, False, 1, 0, False, "peer signal refused"),
            (0, "off", 0, False, 1, 0, False, "peer still live"),
        ):
            with (self.subTest(left=left, credits=credits, spare=spare, queued=queued,
                               exit_delayed=exit_delayed, cleanup_failed=cleanup_failed),
                  isolated_hard_stop() as proc):
                quota_alert.STATE.unlink(missing_ok=True)
                usage_store.store_file().unlink(missing_ok=True)
                next_moves.next_moves_file().unlink(missing_ok=True)
                self.swap.reset_mock()
                self.broadcasts.stops.clear()
                self.broadcasts.account_cleanups.clear()
                _ = self.note(1, credits, left=left)
                if queued:
                    _ = next_moves.add_next_move("workers", 1, "codex1")
                attempts: list[Path] = []
                launches: list[int] = []
                process = ProcessLifetime(34001, "34001")
                peer_process = ProcessLifetime(34002, "34002")
                has_peer = cleanup_failed in ("peer signal refused", "peer still live")
                peer = fixture_worker(cleanup_failed.replace(" ", "-"), parent.id,
                                      backend=staff.CodexBackend(account_home)) if has_peer else worker
                peer_target = codex_hard_stop.WorkerCleanupTarget(worker=peer.id, session=peer.current_session,
                    run=str(run), open_pass="active-pass", director=parent.id, worker_name=peer.name)
                killed_peer = peer_target.copy()
                killed_peer["killed"] = True
                unreadable_target = killed_target.copy()
                del unreadable_target["open_pass"]
                unreadable_target["pass_unreadable"] = "fixture cannot read the active pass"
                transcript = account_home / "sessions" / f"{worker.current_session}.jsonl"
                if cleanup_failed == "unreadable transcript":
                    transcript.unlink()
                    self.assertNotIn(worker.id, staff.local_snapshot().backends)
                leader_disappears = cleanup_failed in (
                    "interrupted", "interrupted after signal", "leader exits on signal", "daemon exits on signal")
                owner_proved_on_retry = cleanup_failed == "owner proved on retry"
                repeated_leader = cleanup_failed == "same leader signalled again"
                lookup_recovers = cleanup_failed == "owner lookup recovers after credits return"
                lookup_times_out = lookup_recovers or cleanup_failed == "owner lookup timeout"
                if (exit_delayed or leader_disappears or lookup_times_out or owner_proved_on_retry
                        or repeated_leader or cleanup_failed == "peer still live"):
                    command = b"/opt/codex"
                    if cleanup_failed == "daemon exits on signal":
                        command += b"\0app-server\0--managed-daemon"
                    _ = write_process(proc, process.pid, 1, command, b"CODEX_HOME=" + os.fsencode(account_home))
                if leader_disappears or repeated_leader:
                    self.write_rollout_descriptor(proc, process.pid, account_home, worker.current_session)
                if lookup_times_out or cleanup_failed == "peer still live":
                    _ = write_process(proc, peer_process.pid, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(account_home))
                scheduled: list[tuple[str, list[codex_hard_stop.WorkerCleanupTarget]]] = []
                pane_queries: list[list[str]] = []
                signalled: list[int] = []
                pass_id = "active-pass"
                monotonic = 0.0
                lock_path = worker_panes._worker_lock_path(worker.id)  # pyright: ignore[reportPrivateUsage]
                if cleanup_failed == "unreadable lock":
                    lock_path.unlink(missing_ok=True)
                    lock_path.mkdir(parents=True)
                write_state = quota_alert._write_state  # pyright: ignore[reportPrivateUsage]

                def interrupt_after_recording_kills(state: quota_alert.State) -> None:
                    write_state(state)
                    if cleanup_failed == "peer still live" and minute == 0 and signalled:
                        requests = state.get("weekly_zero_stop_cleanups", {}).values()
                        peer_request = next((item for item in requests if peer_target in item["workers"]), None)
                        if peer_request is not None and peer_request.get("leader_signalled"):
                            self.assertEqual(peer_request["workers"], [peer_target])
                            self.assertEqual(peer_request["awaiting_exit"], [
                                {"pid": peer_process.pid, "start": peer_process.start}])
                            shutil.rmtree(proc / str(process.pid))
                            raise KeyboardInterrupt

                def stalled_pane_query(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
                    nonlocal monotonic
                    self.assertLess(timeout, herdr.PROGRAM_TIMEOUT_SECONDS)
                    self.assert_quota_state_unlocked()
                    pane_queries.append(argv[3:])
                    monotonic += timeout
                    raise subprocess.TimeoutExpired(argv, timeout)

                def native_process(pid: int, kind: str) -> herdr.NativeAgentProcess:
                    self.assertEqual(kind, "codex")
                    if leader_disappears:
                        self.assertFalse((proc / str(pid)).is_dir())
                        raise FileNotFoundError("the leader exited")
                    if owner_proved_on_retry:
                        raise ValueError("fixture cannot identify the owner without the rollout")
                    if minute and lookup_times_out and (not lookup_recovers or pid == peer_process.pid):
                        raise FileNotFoundError("the leader exited")
                    self.assertTrue(signalled)
                    if lookup_times_out and minute == 0:
                        _ = herdr.Herdr("fixture").result("pane", "process-info", "--pane", "fixture")
                        self.fail("the pane query must time out")
                    owner = peer if pid == peer_process.pid else worker
                    return herdr.NativeAgentProcess(herdr.PaneSessionReport(owner.current_session), str(pid), {})

                def active_dispatch(worker_id: staff.StaffId, _run: Path) -> (
                        progress_history.ActiveDispatch | progress_history.ActiveDispatchUnavailable | progress_history.NoActiveDispatch):
                    if minute == 0 and cleanup_failed != "unreadable lock":
                        row = staff.snapshot().by_id(worker_id)
                        assert row is not None
                        self.assertIsInstance(worker_panes.check_worker_lock(row), worker_panes.Kept)
                    if cleanup_failed == "unreadable pass":
                        if minute == 0:
                            return progress_history.ActiveDispatchUnavailable("fixture cannot read the active pass")
                        return progress_history.NoActiveDispatch()
                    return progress_history.ActiveDispatch(pass_id, ("fixture",))

                def stop_live(home: Path, *, before_signal: codex_hard_stop.AccountCleanupStep,
                              after_signals: codex_hard_stop.AccountSignalStep
                              ) -> codex_hard_stop.HardStopReport:
                    nonlocal pass_id, process
                    attempts.append(home)
                    attempt = len(attempts)
                    signalled.clear()
                    if attempt > 1 and not (attempt == 2 and (
                            not cleanup_failed and not exit_delayed or cleanup_failed == "another kill"
                            or owner_proved_on_retry or repeated_leader)):
                        return codex_hard_stop.HardStopReport((), ())
                    if attempt == 2 and cleanup_failed == "another kill":
                        process = ProcessLifetime(34003, "34003")
                    selected = ((process, peer_process) if has_peer or lookup_times_out else (process,))
                    matches = tuple(codex_hard_stop.CodexTreeProcess(
                        codex_hard_stop.AccountProcess(item, "/opt/codex", ("/opt/codex",)), item)
                        for item in selected)
                    before_signal(matches)
                    saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                    requests = [request for request in saved.get("weekly_zero_stop_cleanups", {}).values()
                                if "pending_owner" in request]
                    if repeated_leader and attempt == 2:
                        request, = saved.get("weekly_zero_stop_cleanups", {}).values()
                        self.assertEqual(request.get("owner_session"), worker.current_session)
                        self.assertEqual(request["workers"], [target])
                    self.assertCountEqual([request["awaiting_exit"] for request in requests],
                                          [] if repeated_leader and attempt == 2 else
                                          [[{"pid": item.pid, "start": item.start}] for item in selected])
                    for request in requests:
                        assert "pending_owner" in request
                        self.assertEqual(request["home"], str(home))
                        self.assertEqual(request["awaiting_exit"], [request["pending_owner"]["leader"]])
                        if repeated_leader or cleanup_failed in ("interrupted", "interrupted after signal", "leader exits on signal"):
                            self.assertEqual(request["pending_owner"].get("session"), worker.current_session)
                            self.assertEqual(request["workers"], [target])
                        else:
                            self.assertEqual(request["workers"], [])
                            captured, = [item for item in request["pending_owner"].get("candidates", [])
                                         if item["worker"] == worker.id]
                            self.assertEqual(captured.get("director"), parent.id)
                            self.assertEqual(captured["session"], worker.current_session)
                            if cleanup_failed != "unreadable pass":
                                self.assertEqual(captured.get("open_pass"), "active-pass")
                    if cleanup_failed == "interrupted":
                        shutil.rmtree(proc / str(process.pid))
                        raise KeyboardInterrupt
                    if attempt == 1 and not cleanup_failed and not exit_delayed:
                        after_signals(())
                        return codex_hard_stop.HardStopReport((), (
                            codex_hard_stop.ProcessStopFailure(process.pid, "fixture could not signal process"),))

                    signalled[:] = [item.pid for item in selected]
                    if cleanup_failed == "pass ID changes after signal":
                        pass_id = "replacement-pass"
                    if cleanup_failed == "peer signal refused":
                        signalled.remove(peer_process.pid)
                    after_signals(tuple(item for item in selected if item.pid in signalled))
                    if leader_disappears or ((owner_proved_on_retry or repeated_leader) and attempt == 2):
                        shutil.rmtree(proc / str(process.pid))
                    if cleanup_failed == "interrupted after signal":
                        raise KeyboardInterrupt
                    if (owner_proved_on_retry or repeated_leader) and attempt == 1:
                        return codex_hard_stop.HardStopReport(tuple(signalled), (), (process,))
                    if cleanup_failed == "peer signal refused":
                        return codex_hard_stop.HardStopReport(tuple(signalled), (
                            codex_hard_stop.ProcessStopFailure(peer_process.pid, "fixture could not signal peer"),))
                    if lookup_times_out or cleanup_failed == "peer still live":
                        return codex_hard_stop.HardStopReport(tuple(signalled), (), selected)
                    if exit_delayed:
                        return codex_hard_stop.HardStopReport((process.pid,), (
                            codex_hard_stop.ProcessStopFailure(process.pid, "exit not confirmed after SIGKILL"),
                        ), (process,))
                    return codex_hard_stop.HardStopReport(tuple(signalled), ())

                def launch_cleanup(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if scope in arguments:
                        launches.append(len(attempts))
                    return launch(arguments, **options)

                # Keep the shell editor for routing and recovery in the main cases.
                use_shell = cleanup_failed in ("", "recovered")
                with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
                      nullcontext() if use_shell else
                      mock.patch.object(quota_alert, "edit_registry", new=edit_fixture_assignments),
                      mock.patch.object(codex_hard_stop, "stop_live", side_effect=stop_live),
                      mock.patch.object(herdr, "native_process", side_effect=native_process),
                      mock.patch.object(progress_history, "active_dispatch", side_effect=active_dispatch),
                      mock.patch.object(quota_alert, "_write_state", side_effect=interrupt_after_recording_kills),
                      mock.patch.object(self.broadcasts, "record_command", side_effect=launch_cleanup) as launched):
                    for minute in ((0, 2, 4) if cleanup_failed else (0, 2)):
                        remaining = 100 if minute and (lookup_recovers or cleanup_failed in ("recovered", "peer still live")) else left
                        if minute == 2 and lookup_recovers:
                            _ = self.note(1, "on", left=remaining)
                        timeout_pane = minute == 0 and lookup_times_out
                        with (worker_panes.worker_id_lock(worker.id) if cleanup_failed == "busy worker" else nullcontext(),
                              mock.patch.object(time, "monotonic", side_effect=lambda: monotonic) if timeout_pane else nullcontext(),
                              mock.patch.object(herdr, "herdr_binary", return_value="/fixture/herdr") if timeout_pane else nullcontext(),
                              mock.patch.object(herdr, "run_program", side_effect=stalled_pane_query) if timeout_pane else nullcontext(),
                              self.assertRaises(KeyboardInterrupt)
                              if minute == 0 and cleanup_failed in (
                                  "interrupted", "interrupted after signal", "peer still live") else nullcontext()):
                            _ = self.alert(self.now + timedelta(minutes=minute), left=remaining, spare_left=spare)
                        with quota_alert.state_file() as state:
                            records = state.get("weekly_zero_stop_cleanups", {})
                            if minute == 0 and cleanup_failed in ("interrupted", "interrupted after signal"):
                                request, = records.values()
                                self.assertEqual(bool(request.get("leader_signalled")), cleanup_failed == "interrupted after signal")
                            if minute == 0 and owner_proved_on_retry:
                                request, = records.values()
                                self.assertEqual(request.get("unreadable_owner"), {"pid": process.pid, "start": process.start})
                                self.assertEqual(request["workers"], [])
                            if minute == 0 and cleanup_failed == "unreadable pass":
                                request, = records.values()
                                self.assertEqual(request["workers"], [unreadable_target])
                            if timeout_pane:
                                self.assertEqual(pane_queries, [["pane", "process-info", "--pane", "fixture"]])
                            if cleanup_failed == "daemon exits on signal":
                                request, = records.values()
                                self.assertEqual(request.get("unreadable_owner"), {"pid": process.pid, "start": process.start})
                                self.assertEqual(request["workers"], [])
                            if lookup_times_out:
                                unknown = [item for item in records.values() if "unreadable_owner" in item]
                                expected_unknown = (process, peer_process) if not lookup_recovers or minute == 0 else (peer_process,)
                                self.assertCountEqual([item.get("unreadable_owner") for item in unknown],
                                    [{"pid": item.pid, "start": item.start} for item in expected_unknown])
                                for item in unknown:
                                    assert "unreadable_owner" in item
                                    waiting = minute == 0 or lookup_recovers and minute == 2
                                    self.assertEqual(item["awaiting_exit"], [item["unreadable_owner"]] if waiting else [])
                                    self.assertIsNone(item.get("completed"))
                            for _, token in self.broadcasts.account_cleanups:
                                scheduled.append((token, records[token]["workers"]))
                        failed = minute == 0 and cleanup_failed in (
                            "recovered", "exhausted", "cleanup exit 1", "unreadable lock",
                            "unreadable transcript", "unreadable pass")
                        self.broadcasts.finish_account_cleanups(1 if failed else 0)
                        if failed:
                            token, _ = scheduled[-1]
                            with quota_alert.state_file() as state:
                                self.assertIsNone(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        if minute == 0 and owner_proved_on_retry:
                            self.write_rollout_descriptor(proc, process.pid, account_home, worker.current_session)
                        if minute == 0 and (owner_proved_on_retry or repeated_leader):
                            pass_id = "retry-pass"
                        if minute == 0 and (exit_delayed or cleanup_failed == "owner lookup timeout"):
                            shutil.rmtree(proc / str(process.pid))
                        if minute == 0 and cleanup_failed == "owner lookup timeout":
                            shutil.rmtree(proc / str(peer_process.pid))
                        if minute == 2 and lookup_recovers:
                            shutil.rmtree(proc / str(process.pid))
                            shutil.rmtree(proc / str(peer_process.pid))
                        if minute == 0 and cleanup_failed == "unreadable lock":
                            lock_path.rmdir()
                        if minute == 0 and cleanup_failed == "unreadable transcript":
                            fixture_session(worker.current_session, staff.CodexBackend(account_home))
                        if minute == 2 and cleanup_failed == "peer still live":
                            self.assertEqual([workers for _, workers in scheduled], [[killed_target]])
                            shutil.rmtree(proc / str(peer_process.pid))
                    if stops:
                        _ = self.note(1, "on")
                        _ = self.alert(self.now + timedelta(minutes=6))
                        _ = self.note(1, "off", left=100)
                        _ = self.alert(self.now + timedelta(minutes=8), left=100)
                account_options = [argument for call in launched.call_args_list for argument in cast(list[str], call.args[0])
                                   if argument.startswith(f"--setenv={codex_hard_stop.CLEANUP_HOME_ENV}=")]
                expected_attempts = {"": 2 * stops, "exhausted": 3, "recovered": 1, "another kill": 3,
                                     "leader exits on signal": 3, "cleanup exit 1": 3, "peer signal refused": 3,
                                     "pass ID changes after signal": 3, "daemon exits on signal": 3,
                                     "owner lookup recovers after credits return": 1,
                                     "busy worker": 3, "unreadable lock": 3, "interrupted": 3, "unreadable transcript": 3,
                                     "interrupted after signal": 3, "owner proved on retry": 3, "same leader signalled again": 3,
                                     "unreadable pass": 3, "owner lookup timeout": 3, "peer still live": 1}
                expected_launches = {"": [2] * stops, "exhausted": [1, 2], "recovered": [1, 1],
                                     "another kill": [1, 2], "busy worker": [1], "unreadable lock": [1, 2], "interrupted": [],
                                     "interrupted after signal": [2], "owner proved on retry": [2], "same leader signalled again": [2],
                                     "unreadable transcript": [1, 2], "unreadable pass": [1, 2], "owner lookup timeout": [],
                                     "pass ID changes after signal": [1], "daemon exits on signal": [],
                                     "owner lookup recovers after credits return": [1],
                                     "leader exits on signal": [1], "cleanup exit 1": [1, 2], "peer signal refused": [1],
                                     "peer still live": [1, 1]}
                self.assertEqual(attempts, [account_home] * expected_attempts[cleanup_failed])
                self.assertEqual(launches, expected_launches[cleanup_failed])
                self.assertEqual(account_options, [scope] * len(launches))
                self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"]] * len(launches))
                self.assertEqual(self.swap.call_count, moves_started)
                if cleanup_failed == "another kill":
                    self.assertEqual([workers for _, workers in scheduled], [[killed_target], [killed_target]])
                    self.assertNotEqual(scheduled[0][0], scheduled[1][0])
                elif cleanup_failed in ("recovered", "exhausted", "cleanup exit 1", "unreadable lock", "unreadable transcript"):
                    self.assertEqual(scheduled[0], scheduled[1])
                elif cleanup_failed == "peer still live":
                    self.assertEqual([workers for _, workers in scheduled], [[killed_target], [killed_peer]])
                elif cleanup_failed == "unreadable pass":
                    self.assertEqual([workers for _, workers in scheduled], [[unreadable_target], [unreadable_target]])
                elif cleanup_failed == "interrupted":
                    self.assertEqual(scheduled, [])
                elif cleanup_failed and cleanup_failed not in ("owner lookup timeout", "daemon exits on signal"):
                    self.assertEqual([workers for _, workers in scheduled], [[killed_target]])
                if moves_started:
                    self.assertEqual(self.swap.call_args.kwargs["worker_moves"], "detach")
                if queued:
                    self.assertEqual(len(next_moves.read_next_moves()), 1)
                    self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")


class RecipientFailureTests(unittest.TestCase):
    def test_relay_reports_an_absent_or_closed_recipient(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (root / "accounts.conf").write_text(
            "# whole: 1..\nquota_relay_timeout_seconds=10\n", encoding="utf-8")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(root)}),
              mock.patch.object(send_budget, "seconds", return_value=10.0)):
            for code, header in ((SEND_ABSENT_EXIT, "ABSENT"), (SEND_CLOSED_EXIT, "CLOSED")):
                reply = subprocess.CompletedProcess([], code, f"{header}: fixture unavailable", "")
                with self.subTest(header=header), mock.patch.object(subprocess, "run", return_value=reply):
                    self.assertEqual(quota_alert.relay("fixture", "message", None), f"stdout: {reply.stdout}")

    def test_user_push_reports_an_absent_or_closed_recipient(self) -> None:
        push = RenderedPush("fixture", "fixture", "note", "Fixture", NoActionRequired(), "Fixture", {})
        with (mock.patch.object(review, "user_send_seconds", return_value=5.0),
              mock.patch.object(send_budget, "user_seconds", return_value=5.0)):
            for code, header in ((SEND_ABSENT_EXIT, "ABSENT"), (SEND_CLOSED_EXIT, "CLOSED")):
                reply = subprocess.CompletedProcess([], code, f"{header}: fixture unavailable", "")
                with self.subTest(header=header), mock.patch.object(subprocess, "run", return_value=reply):
                    self.assertEqual(quota_alert.tell_user(push), quota_alert.PushFailed(f"stdout: {reply.stdout}"))


class CreditForecastTests(support.CodexZeroEpisodeFixture):
    def test_credit_forecast_uses_the_same_gap_limit_as_the_page(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        now = self.now + timedelta(hours=1)
        for minutes, expected in (
            ((0, 60), "90 credits left; the run-out time is unknown."),
            (range(0, 61, 10), f"90 credits left; they run out about {now + timedelta(minutes=90):%a %H:%M}."),
        ):
            with self.subTest(minutes=minutes):
                quota_alert.STATE.unlink(missing_ok=True)
                _ = self.alert()
                self.phone.reset_mock()
                self.history([(minute, 150 - minute) for minute in minutes])
                _ = self.alert(now, balance="90")
                forecast, = self.zero_pushes()
                self.assertEqual(forecast.id, "quota.codex_credits_forecast")
                self.assertEqual(forecast.message, expected)

    def test_credit_forecast_reports_zero_balance_without_history(self) -> None:
        _ = self.alert()
        self.phone.reset_mock()
        _ = self.alert(self.now + timedelta(hours=1), balance="0")
        forecast, = self.zero_pushes()
        self.assertEqual(forecast.message, "The paid credits are used up.")


def write_settings(config: quota_alert.Config) -> None:
    """Write the four settings with their configured types."""
    _ = conf.path("showrunners").write_text(
        f"# range: 0..\nthreshold_percent={config['threshold_percent']}\n"
        + f"# range: 0..\nstall_minutes={config['stall_minutes']}\n"
        + f"faults_to={config['faults_to']}\nalways={' '.join(config['always'])}\n")


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_shutdown_hold_has_its_own_blocked_head_line(self) -> None:
        detail = "accounts: claude4 is held by a shutdown; no session was stopped"
        reason = quota_alert.TargetHeldByShutdown(detail)
        self.assertEqual(quota_alert.blocked_next_move_line("units", "claude4", "head", reason),
                         "units 1 → claude4 due, " + detail)
        self.assertNotEqual(quota_alert.blocked_next_move_reason_key(reason),
                            quota_alert.blocked_next_move_reason_key(quota_alert.TargetPreparationRefused(detail)))

    def test_failed_login_renewal_has_its_own_blocked_head_line(self) -> None:
        reason = quota_alert.TargetLoginRenewalFailed("timed out after 120 s")
        self.assertEqual(quota_alert.blocked_next_move_line("units", "claude4", "head", reason),
            "units 1 → claude4 due, claude4's login expired, and a probe session on it failed "
            + "(timed out after 120 s). Run claude4 login in a terminal.")
        self.assertNotEqual(quota_alert.blocked_next_move_reason_key(reason),
            quota_alert.blocked_next_move_reason_key(quota_alert.TargetReadingUnavailable(quota_alert.NoTargetReading())))

    def test_a_claim_during_a_codex_save_keeps_both_results(self) -> None:
        home = self.root / ".codex"
        login = "reader@example.invalid"
        worker = agent_accounts.KnownCodexAccount(home, "worker@example.invalid", "codex1")
        report = Report("Codex", email=worker.login, quotas=[Quota("Weekly", 40, None)])
        readings = quota_alert.CodexAlertPassReadings(
            accounts.CodexWorkersAccount(worker.label, home), worker,
            (quota_alert.CodexHomeReading(home, report, self.now),))
        merging, claiming = Event(), Event()
        merge = usage_store.merge

        def merge_while_claim_starts(stored: usage_store.UsageReadings,
                                    reports: list[Report], at: datetime) -> bool:
            merging.set()
            with usage_store.store_file().with_name("usage.lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(claiming.wait(timeout=TEST_HANG_GUARD_SECS))
            return merge(stored, reports, at)

        def claim() -> agent_accounts.UsageReadClaim | agent_accounts.UsageReadHeld:
            self.assertTrue(merging.wait(timeout=TEST_HANG_GUARD_SECS))
            claiming.set()
            return usage_store.claim_read(login, self.now)

        with (mock.patch.object(usage_store, "merge", side_effect=merge_while_claim_starts),
              ThreadPoolExecutor(max_workers=2) as pool):
            saved = pool.submit(quota_alert._save_codex_readings, readings, self.now)  # pyright: ignore[reportPrivateUsage]
            claimed = pool.submit(claim)
            saved.result(timeout=TEST_HANG_GUARD_SECS)
            result = claimed.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertIsInstance(result, agent_accounts.UsageReadClaim)
        stored = usage_store.load()
        self.assertEqual(stored[login].get("attempted_at"), self.now.isoformat())
        self.assertEqual(stored[usage_store.key("Codex", worker.login)].get("weekly", {}).get("left"), 60)
        self.assertIsInstance(usage_store.claim_read(login, self.now + timedelta(seconds=1)),
                              agent_accounts.UsageReadHeld)

    def test_quota_config_uses_shared_showrunner_settings(self) -> None:
        self.assertEqual(quota_alert.Config.__module__, "scripts.production.showrunners")
        self.assertEqual(quota_alert.load_settings_from.__module__, "scripts.production.showrunners")

    def test_setup_blocks_real_phone_sends(self) -> None:
        """Guard the fixture patch that prevents real phone sends."""
        self.assertIsNot(quota_alert.tell_user, REAL_TELL_USER)

    def test_load_config_reads_the_shared_configuration(self) -> None:
        folder = self.root / "named-config"
        folder.mkdir()
        named_config = folder / "showrunners.conf"
        _ = named_config.write_text(("""# range: 0..
threshold_percent=7
# range: 0..
stall_minutes=9
faults_to=fault-handler
always=always-there
"""), encoding="utf-8")

        with mock.patch.dict(os.environ, {"CONF_DIR": str(folder)}):
            config = quota_alert.load_config()

        self.assertEqual(config["threshold_percent"], 7)
        self.assertEqual(config["always"], ["always-there"])
        # Read showrunners from the staff record.
        self.assertNotIn("showrunners", config)

    def test_codex_two_percent_reminder_pushes_once_per_episode_without_session_repeat(self) -> None:
        config = quota_alert.load_config()
        config["threshold_percent"] = 2
        write_settings(config)
        for minute, left in ((0, "3"), (2, "2"), (10, "1"), (32, "1")):
            _ = self.alert([self.note("codex1.md", "active", left)], self.now + timedelta(minutes=minute))
            self.assertEqual(len(self.noted), 0 if minute == 0 else 1)
        push = self.noted[0]
        self.assertEqual(push.id, "quota.codex_next_move")
        self.assertEqual(push.title, "codex1 has 2% left; paid credits next")
        self.assertEqual(push.body, "")
        self.assertEqual(push.action, NoActionRequired())
        self.assertEqual(self.sent, [])
        _ = self.alert([self.note("codex1.md", "active", "80")], self.now + timedelta(minutes=34))
        self.sent.clear()  # Restoration notices remain in Phase54.
        _ = self.alert([self.note("codex1.md", "active", "2")], self.now + timedelta(minutes=36))
        self.assertEqual(len(self.noted), 2)
        self.assertEqual(self.sent, [])

    def test_workers_self_target_keeps_the_low_reminder_due_without_pushing_a_fallback(self) -> None:
        config = quota_alert.load_config()
        config["threshold_percent"] = 2
        write_settings(config)
        entry = next_moves.add_next_move("workers", 1, "codex1")
        note = self.note("codex1.md", "active", "2")
        for minute in (0, 2, 32):
            _ = self.alert([note], self.now + timedelta(minutes=minute))
        self.assertEqual(quota_alert.codex_next_move_push(note, now=self.now),
                         quota_alert.QuotaStatusNote("codex1", "the queued next entry targets the current account"))
        self.assertEqual(self.noted, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(next_moves.read_next_moves(), (entry,))
        with quota_alert.state_file() as state:
            self.assertEqual(state["episodes"]["codex1"].get("push"), "due")

    def test_no_worker_mode_that_stays_on_repeats_the_worker_stop_after_the_wait(self) -> None:
        launched: list[list[str]] = []
        record = self.broadcasts.record_command

        def launch(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            launched.append(arguments)
            return record(arguments, **options)

        with mock.patch.object(self.broadcasts, "record_command", side_effect=launch):
            with quota_alert.state_file() as state:
                state["no_worker_mode"] = True
            with quota_alert.state_file() as state:
                stamp = datetime.fromisoformat(state.get("no_worker_stop_at", ""))
            self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"]])
            with quota_alert.state_file() as state:
                wait = timedelta(minutes=conf.read("accounts").whole("no_worker_stop_repeat_minutes"))
                state["no_worker_stop_at"] = (stamp - wait).isoformat()
            with quota_alert.state_file() as state:
                self.assertGreaterEqual(datetime.fromisoformat(state.get("no_worker_stop_at", "")), stamp)
            self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"], ["worker_capacity.py", "stop", "--repeat"]])
            with quota_alert.state_file() as state:
                state["no_worker_mode"] = False
            with quota_alert.state_file() as state:
                self.assertNotIn("no_worker_stop_at", state)
        stops = [arguments for arguments in launched if "worker_capacity.py" in " ".join(arguments)]
        self.assertEqual(len(stops), 2)
        for arguments in stops:
            self.assertIn(f"--unit={quota_alert.WORKER_STOP_UNIT}", arguments)

    def test_runnable_workers_entry_keeps_the_reminder_due_until_removed(self) -> None:
        config = quota_alert.load_config()
        config["threshold_percent"] = 2
        write_settings(config)
        _ = next_moves.add_next_move("workers", 1, "codex2")
        note = self.note("codex1.md", "active", "2")
        _ = self.alert([note], self.now)
        self.assertEqual((self.noted, self.sent), ([], []))
        with quota_alert.state_file() as state:
            self.assertEqual(state["episodes"]["codex1"].get("push"), "due")
        next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
        _ = self.alert([note], self.now + timedelta(minutes=2))
        self.assertEqual([push.id for push in self.noted], ["quota.codex_next_move"])
        self.assertEqual(self.sent, [])

    def test_unreadable_claude_history_makes_log_coverage_empty_for_the_reminder(self) -> None:
        entry = next_moves.add_next_move("units", 1, "claude3")
        history = accounts.roles_history_file()
        history.parent.mkdir(parents=True, exist_ok=True)
        _ = history.write_bytes(b"not JSON\n")
        _ = self.alert([self.note("claude2.md", "active", "1")], self.now)
        self.assertEqual([push.id for push in self.noted], ["quota.claude_next_move"])
        self.assertEqual(self.sent, [])
        self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_episode_without_push_marker_never_sends_old_news(self) -> None:
        stamp = self.now.isoformat(timespec="seconds")
        _ = quota_alert.STATE.write_text(json.dumps({
            "episodes": {"claude2": {"since": stamp, "last": {}}},
        }))
        _ = self.alert([self.note("claude2.md", "active", "0")], self.now)
        self.assertEqual((self.pushed, self.noted, self.sent), ([], [], []))
        with quota_alert.state_file() as state:
            self.assertNotIn("push", state["episodes"]["claude2"])

    def test_codex_weekly_zero_status_pushes_once_without_a_next_move_reminder(self) -> None:
        note = self.note("codex1.md", "active", "0", credit_balance="60498")
        _ = self.alert([note], self.now)
        self.assertEqual(self.noted, [])
        self.assertEqual(len(self.pushed), 1)
        title, body, ask = self.pushed[0]
        self.assertEqual(title, "codex1 now spends paid credits: 60,498 left")
        self.assertEqual(body, "")
        self.assertEqual(ask.need, "decision")
        with quota_alert.state_file() as state:
            self.assertIn("codex1", state["episodes"])
            self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], self.now.isoformat(timespec="seconds"))
        _ = self.alert([note], self.now + timedelta(minutes=30))
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.noted, [])

    def test_outgoing_account_refusal_is_logged_without_a_phone_push(self) -> None:
        """F005: a refusal from an account no longer used needs no user action."""
        outgoing = self.note("codex1.md", "inactive", "0", login="old@example.invalid")
        current = self.note("codex2.md", "active", "90", login="someone@example.com")
        accounts.set_role("workers", "codex2")
        readings = self.alert_readings([outgoing, current], self.now)
        refusing = agent_accounts.KnownCodexAccount(self.root / "outgoing", "old@example.invalid", "codex1")
        lines = quota_alert.blocked([outgoing, current], refusing, self.now, selection=readings).lines
        self.assertEqual((self.pushed, self.sent), ([], []))
        self.assertIn("quota status codex1: Codex refused work on codex1, the outgoing account. Nothing switched to Claude.", lines)
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)
            notice = state.get("refusal_notices", {}).get(str(refusing.home))
            assert notice is not None and notice["kind"] == "known"
            self.assertEqual(notice.get("push"), self.now.isoformat(timespec="seconds"))

    def test_switch_to_a_low_account_is_not_a_restore(self) -> None:
        _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
        _ = self.recipients()
        _ = self.alert([self.note("codex1.md", "inactive", "0", login="old@example.invalid"), self.note("codex2.md", "active", "1")],
                              self.now + timedelta(minutes=2))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.noted[-1].values["account"], "codex2")

    def test_partial_discovery_uses_the_unknown_inventory_fallback(self) -> None:
        partial = showrunners.ShowrunnerDiscovery(running("healthy"), (
            showrunners.ShowrunnerLookupFailure("missing", "fixture lookup failed"),))
        with mock.patch.object(quota_alert, "registered_showrunners", return_value=partial):
            self.assertEqual(quota_alert.showrunners_now(), [])

    def test_retained_notice_recipients_include_configured_sessions_and_showrunners_once(self) -> None:
        from scripts.production.staff_test_support import fixture_member

        members = [fixture_member("producer", name=name) for name in ("natedev", "boss of bosses", "new director")]
        with (mock.patch.object(quota_alert, "recipients", REAL_RECIPIENTS),
              mock.patch.object(quota_alert, "registered_showrunners",
                  return_value=running("natedev", "boss of bosses", "new director"))):
            self.assertEqual(quota_alert.recipients(quota_alert.load_config()), [str(row.id) for row in members])
            self.assertEqual(quota_alert.recipients(quota_alert.load_config(), "natedev"),
                             [str(row.id) for row in members[1:]])

    def test_recipient_identity_merges_ids_names_and_the_here_exclusion(self) -> None:
        from scripts.message import sessions
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member, fixture_runtime_id

        owner = fixture_member("producer", name="natedev")
        current = fixture_runtime_id("notice-current-session")
        owner = staff.update_current_session(owner.current_session, staff.native_id(current))
        config = quota_alert.load_config()
        config["always"] = [str(owner.id), f"session:{current}", "natedev"]
        with (mock.patch.object(quota_alert, "recipients", REAL_RECIPIENTS),
              mock.patch.object(sessions, "read_registry", side_effect=AssertionError("no registry name lookup")),
              mock.patch.object(quota_alert, "registered_showrunners", return_value=running("natedev"))):
            self.assertEqual(quota_alert.recipients(config), [str(owner.id)])
            for here in (str(owner.id), f"session:{current}", "natedev"):
                with self.subTest(here=here):
                    self.assertEqual(quota_alert.recipients(config, here), [])
            owner = staff.rename(owner.id, "renamed-owner")
            with self.assertRaisesRegex(ValueError, "natedev: no staff recipient"):
                _ = quota_alert.recipients(config)
        with (mock.patch.object(quota_alert, "recipients", REAL_RECIPIENTS),
              mock.patch.object(quota_alert, "registered_showrunners", return_value=running("renamed-owner"))):
            config["always"] = [str(owner.id), "renamed-owner"]
            self.assertEqual(quota_alert.recipients(config), [str(owner.id)])
            config["always"] = [f"session:{current}", "uds:/private.sock"]
            self.assertEqual(quota_alert.recipients(config), [f"session:{current}", "uds:/private.sock"])

    def test_low_recovery_closes_the_episode_without_telling_sessions(self) -> None:
        _ = self.alert([self.note("codex1.md", "active", "1")], self.now)
        _ = self.alert([self.note("codex1.md", "active", "100")], self.now + timedelta(minutes=2))
        self.assertEqual(self.sent, [])
        with quota_alert.state_file() as state:
            self.assertNotIn("codex1", state["episodes"])

    def test_refresh_after_recovery_tells_no_session(self) -> None:
        _ = self.alert([self.note("codex1.md", "active", "1")], self.now)
        notes: Notes = [self.note("codex1.md", "active", "100")]
        _ = self.alert(notes, self.now + timedelta(minutes=2))
        lines = self.refresh(notes, "natedev", self.now + timedelta(minutes=3))
        self.assertIn("notes refreshed; nobody was told", lines)
        self.assertEqual(self.sent, [])

    def test_refresh_low_allowance_tells_no_session(self) -> None:
        lines = self.refresh([self.note("codex1.md", "active", "1")], "natedev", self.now)
        self.assertIn("notes refreshed; nobody was told", lines)
        self.assertEqual(self.sent, [])

    def test_current_session_is_found_up_the_process_tree(self) -> None:
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member

        owner = fixture_member("producer", name="boss of bosses")
        sessions = self.root / "sessions"
        sessions.mkdir()
        parent, grandparent = 12001, 12002
        with (mock.patch.object(quota_alert, "SESSIONS", sessions),
              mock.patch.object(os, "getppid", return_value=parent),
              mock.patch.object(subprocess, "run", side_effect=[
                  subprocess.CompletedProcess(["ps"], 0, str(grandparent), ""),
                  subprocess.CompletedProcess(["ps"], 0, "1", ""),
                  subprocess.CompletedProcess(["ps"], 0, str(grandparent), ""),
                  subprocess.CompletedProcess(["ps"], 0, str(grandparent), ""),
              ])):
            self.assertIsNone(quota_alert.current_session())
            # Two levels up, so the walk past a parent with no session file is exercised.
            _ = (sessions / f"{grandparent}.json").write_text(json.dumps({"name": "stale registry label", "sessionId": owner.current_session}))
            self.assertEqual(quota_alert.current_session(), "boss of bosses")
            _ = staff.rename(owner.id, "renamed-owner")
            self.assertEqual(quota_alert.current_session(), "renamed-owner")

    def test_inactive_above_threshold_unknown_or_reset_notes_are_quiet(self) -> None:
        past = local_reset(self.now - timedelta(hours=1))
        notes: Notes = [self.note("codex2.md", "inactive", "0"), self.note("claude1.md", "active", "2"),
                        self.note("claude2.md", "active", "null"), self.note("codex1.md", "active", "0", past)]
        with conf.path("showrunners").open("a", encoding="utf-8") as settings:
            _ = settings.write("token_expiry.lead_days=30 7\n"
                               + "token_expiry.hana_linux_runners.ends=2099-01-01\n"
                               + "token_expiry.hana_macos_runner_query.ends=2099-01-01\n")
        self.assertEqual(self.alert(notes, self.now), [])
        self.assertEqual(self.sent, [])

    def test_claude_running_out_switches_nothing(self) -> None:
        _ = self.alert([self.note("claude2.md", "active", "0")], self.now)
        self.assertEqual(self.assignments()["direct"], "codex")
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.noted), 1)
        self.assertIsNone(quota_alert.notice(lambda: "natedev"))

    def test_codex_work_includes_legacy_and_canonical_worker_profiles(self) -> None:
        registry = conf.path("models")
        self.assertTrue(registry.resolve().is_relative_to(self.root.resolve()))
        legacy = "[assignments]\ndirect=codex\n[direct.claude]\nimpl=opus:high\n"
        for configuration, expected, switchable in (
            (legacy, ["direct"], ["direct"]),
            (legacy + "[roles]\nproducer.fixture.model=codex:sol:high\n", ["direct"], ["direct"]),
            ("[roles]\nworker.implement.model=codex:sol:high\nworker.test.model=claude:opus:high\nworker.service_tier=flex\n"
             + "[direct.claude]\nimpl=opus:high\ntest=opus:high\n", ["direct.impl", "worker.implement"], ["direct.impl"]),
        ):
            with self.subTest(configuration=configuration):
                _ = registry.write_text(configuration)
                assignments = quota_alert.registry_assignments()
                self.assertEqual(quota_alert.codex_work(assignments), expected)
                self.assertEqual(quota_alert.codex_work(assignments, switchable_only=True), switchable)


class QuotaMigrationTests(support.QuotaMigrationFixture):
    def test_empty_codex_pool_switches_and_restores_the_same_work_across_migration(self) -> None:
        fixtures = Path(models_registry.__file__).with_name("fixtures") / "role_migration"
        registry = self.root / "config" / "models.conf"
        cli_path = registry.with_name("cli.conf")
        self.assertEqual({path.name for path in registry.parent.iterdir()},
                         {"accounts.conf", "cli.conf", "models.conf", "set_model.conf", "showrunners.conf", "shutdown.conf"})
        cache = self.root / "models_cache.json"
        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        worker_tasks = ("impl", "test", "fix", "review")
        cli_tasks = ("interactive", "merge_branch")

        class InterruptedSwitch(BaseException):
            pass

        def selections(*, cli_host: str = "") -> dict[str, str]:
            snapshot = models_registry.launch_snapshot()
            return {**{f"direct.{task}": models_registry.worker_launch_settings(task, configuration=snapshot).kind
                       for task in worker_tasks},
                    **{f"cli.{task}": models_registry.cli_family(task, snapshot, host_name=cli_host)
                       for task in cli_tasks},
                    "cli.hand_made": models_registry.launch_settings("cli", "hand_made", "claude",
                                                                    configuration=snapshot).kind}

        def git(*arguments: str) -> None:
            _ = subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *arguments],
                               cwd=self.root, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)

        def fixture(form: str) -> models_registry.ConfigurationPair:
            models, cli = ((fixtures / form / f"{path.name}.fixture").read_text(encoding="utf-8")
                           for path in (registry, cli_path))
            return models_registry.ConfigurationPair(models, cli)

        def migrate(pair: models_registry.ConfigurationPair) -> models_registry.ConfigurationPair:
            return models_registry._role_migration_candidate(pair)  # pyright: ignore[reportPrivateUsage]

        def install(pair: models_registry.ConfigurationPair) -> None:
            _ = registry.write_text(pair.models)
            _ = cli_path.write_text(pair.cli)

        git("init", "-q")
        legacy = fixture("legacy")
        journal = waiting_rows.journal_path()
        self.assertTrue(journal.is_relative_to(self.root))
        catalog = registry_rows.parse_registry(legacy.models)["codex.agents"]
        _ = cache.write_text(json.dumps({"models": [{"slug": slug, "visibility": "list"} for slug in catalog]}))
        (self.root / "synced").touch()
        after_switch = {"direct.impl": "claude", "direct.test": "claude", "direct.fix": "claude",
                        "direct.review": "claude", "cli.interactive": "claude", "cli.merge_branch": "claude",
                        "cli.hand_made": "claude"}
        all_codex = ("direct.impl", "direct.test", "direct.fix", "direct.review")
        except_test = ("direct.impl", "direct.fix", "direct.review")
        all_claude_overrides = "\n".join(("direct=codex", *(f"{task}=claude" for task in all_codex)))
        claude_group = all_claude_overrides.replace("direct=codex", "direct=claude")
        codex_cli_tasks = "cli.interactive=codex\ncli.merge_branch=codex"
        missing_cli = "Missing Claude merge model"
        no_worker_switch = "Claude group with all passes on Claude"
        no_worker_group = "No group with all passes on Claude"
        host_override = "Host CLI family on Codex"
        manual_edit = "Manual Claude edit of an exact pass"
        inherited_edit = "Manual Claude edit of an inherited pass"
        cli_only = "Task families in cli.conf only"
        cli_shadowed = "CLI group in both files"
        mixed_cli = "Native CLI task and legacy CLI group"
        pinned_cli = "Codex-only CLI with a legacy group"
        shadowed_missing_cli = "Shadowed CLI task without a Claude model"
        same_profile = "Manual save of the current inherited Claude profile"
        exact_codex = "Manual Codex pass before fallback"
        refused_switch = (missing_cli, shadowed_missing_cli)
        cases = (
            ("inherited worker defaults", "direct=codex", "cli=codex", all_codex, (),
             ("named producer", "checked-in migration", "migrated", "migrate after switch", "migrated CLI save failure")),
            ("Claude override", "direct=codex\ndirect.test=claude", "cli=claude\ncli.merge_branch=codex", except_test, (),
             ("partial roles", "migrated", "migrate after switch", "legacy pending", "migrate with pending switch")),
            ("CLI task assignments", "direct=codex\ndirect.test=claude", "cli.interactive=codex\ncli.merge_branch=claude",
             except_test, (), ("partial roles", "migrated")),
            ("Codex override on Claude group", "direct=claude\ndirect.test=codex", "cli=codex", (), ("direct.test",),
             ("partial roles", "migrated", "migrate after switch", "legacy pending", "migrate with pending switch")),
            ("Codex override on Codex group", "direct=codex\ndirect.test=codex", "cli=codex", except_test, ("direct.test",),
             ("partial roles", "migrated", "migrate after switch")),
            ("CLI default with all passes on Claude", all_claude_overrides, "cli=codex", (), (),
             ("partial roles", "migrated")),
            ("CLI task assignments with all passes on Claude", all_claude_overrides,
             codex_cli_tasks, (), (), ("partial roles", "migrated")),
            (no_worker_switch, claude_group, codex_cli_tasks, (), (), ("partial roles", "migrated")),
            (no_worker_group, all_claude_overrides.split("\n", 1)[1], "", (), (), ("migrated",)),
            (host_override, "direct=codex", "cli=codex", all_codex, (), ("migrated", "migrate after switch")),
            (manual_edit, "direct=codex\ndirect.test=claude", "cli=codex", except_test, (),
             ("migrated", "migrate after switch")),
            (inherited_edit, "direct=codex", "cli=codex", except_test, (),
             ("partial roles", "migrated", "migrate after switch")),
            (cli_only, "direct=codex", "", all_codex, (), ("partial roles", "migrated")),
            (cli_shadowed, "direct=codex", "cli=codex", all_codex, (), ("partial roles", "migrated")),
            (mixed_cli, "direct=codex", "cli=codex", all_codex, (), ("partial roles", "migrated")),
            (missing_cli, all_claude_overrides, codex_cli_tasks, (), (), ("partial roles", "migrated")),
            (pinned_cli, "direct=codex", "cli=codex", all_codex, (), ("partial roles", "migrated")),
            (shadowed_missing_cli, "direct=codex", codex_cli_tasks, (), (), ("partial roles", "migrated")),
            (same_profile, "direct=codex", "cli=codex", except_test, (), ("partial roles", "migrated")),
            (exact_codex, "direct=codex", "cli=codex", except_test, ("direct.test",), ("partial roles", "migrated")),
        )
        at = self.now
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0", "CODEX_MODELS_CACHE_FILE": str(cache)}),
              mock.patch.object(quota_alert, "registry_assignments", new=registry_assignments),
              mock.patch.object(quota_alert, "edit_registry", new=REAL_EDIT_REGISTRY),
              mock.patch.object(quota_alert, "quota_test_role", return_value=""),
              mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.NoResetKnown(), ()))):
            for label, worker_rows, cli_rows, restored, owed, variants in cases:
                native_tasks = (cli_tasks if label in (cli_only, cli_shadowed, pinned_cli) else
                                ("interactive",) if label == mixed_cli else ())
                expected_switch = after_switch | {f"cli.{task}": "codex" for task in native_tasks}
                legacy_models = legacy.models.replace("\ndirect=codex\n", f"\n{worker_rows}\n").replace(
                    "\ncli=codex\n", f"\n{cli_rows}\n")
                baseline = None
                for variant in ("legacy", *variants):
                    with self.subTest(case=label, form=variant), tempfile.TemporaryDirectory(dir=self.root) as folder, (
                        mock.patch.object(quota_alert, "STATE", Path(folder) / "quota.json")
                    ):
                        at += timedelta(days=4)
                        journal.unlink(missing_ok=True)
                        cli_text = legacy.cli
                        if label in refused_switch:
                            cli_text = "".join(line for line in cli_text.splitlines(keepends=True)
                                               if not line.startswith("merge_branch.claude.model="))
                        if label == pinned_cli:
                            cli_text = "".join(line for line in cli_text.splitlines(keepends=True)
                                               if not line.startswith(("merge_branch.claude.model=", "interactive.claude.model=")))
                        if label in (no_worker_group, cli_shadowed, shadowed_missing_cli):
                            cli_text += "\n# one of: claude, codex\nfamily=codex\n"
                        if label in (cli_only, mixed_cli):
                            for task in native_tasks:
                                cli_text += f"\n# one of: claude, codex\n{task}.family=codex\n"
                        if label == host_override:
                            cli_text += f"\n# one of: claude, codex\nfamily.{role_map.ROLE_MAP_HOST}=codex\n"
                        pair = models_registry.ConfigurationPair(legacy_models, cli_text)
                        cli_failed = variant == "migrated CLI save failure"
                        if variant == "checked-in migration":
                            pair = fixture("migrated")
                        elif variant == "migrated" or cli_failed:
                            pair = migrate(pair)
                        elif variant == "partial roles":
                            rows = registry_rows.parse_registry(pair.models)
                            family = rows["assignments"].get("direct.test") or rows["assignments"]["direct"]
                            model = rows[f"direct.{family}"]["test"]
                            pair = pair._replace(models=pair.models + f"\n[roles]\nworker.test.model={family}:{model}\n")
                        elif variant == "named producer":
                            pair = pair._replace(models=pair.models + "\n[roles]\nproducer.fixture.model=codex:sol:high\n")
                        install(pair)
                        git("add", str(registry), str(cli_path))
                        git("commit", "--allow-empty", "-qm", "Seed the quota registry")
                        if label == exact_codex:
                            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                                self.assertEqual(set_model.run("test", "sol", "medium"), 0)
                        before = selections()
                        if label in (no_worker_switch, no_worker_group, *refused_switch):
                            with quota_alert.state_file() as state:
                                switch = quota_alert.switch_to_claude(state, self.note(1), at.isoformat(), owner)
                                if label in refused_switch:
                                    assert isinstance(switch, quota_alert.CodexWorkSwitchFailed)
                                    self.assertIn("[cli.claude] has no row 'merge_branch'", switch.cause)
                                else:
                                    self.assertIsInstance(switch, quota_alert.NoWorkOnCodex)
                                later = at + timedelta(days=3)
                                self.assertIsInstance(quota_alert.switch_back(state, later, self.readings(later, left=100)),
                                                      quota_alert.NoCodexFallbackRestoration)
                            self.assertEqual(selections(), before)
                            self.assertEqual((registry.read_text(), cli_path.read_text()), tuple(pair[:2]))
                            continue
                        pending = variant in ("legacy pending", "migrate with pending switch")
                        if cli_failed:
                            shim = Path(folder) / "fail-cli-save.sh"
                            _ = shim.write_text(f"""source {shlex.quote(str(quota_alert.AGENTS))}
_models_cli_edit() {{
    if [[ "$1" == cli-save ]]; then
        echo 'fixture cannot save cli.conf' >&2
        return 1
    fi
}}
""")
                            with (mock.patch.object(quota_alert, "AGENTS", shim), quota_alert.state_file() as state):
                                switch = quota_alert.switch_to_claude(state, self.note(1), at.isoformat(), owner)
                                assert isinstance(switch, quota_alert.CodexWorkSwitchFailed)
                                self.assertIn("fixture cannot save cli.conf", switch.cause)
                                self.assertIn("pending_switch", state)
                                self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)
                        elif pending:
                            with (mock.patch.object(quota_alert, "_record_claude_switch", side_effect=InterruptedSwitch),
                                  self.assertRaises(InterruptedSwitch)):
                                _ = quota_alert.blocked([self.note(1)], owner, at, selection=self.readings(at),
                                                        window=refusals.KnownWindow("weekly"))
                        else:
                            refused = quota_alert.blocked([self.note(1)], owner, at, selection=self.readings(at),
                                                         window=refusals.KnownWindow("weekly"))
                            self.assertIsInstance(refused, quota_alert.RefusalRecordedAndRouted)
                            self.assertTrue(any(line.startswith("switched to claude for ") for line in refused.lines),
                                            refused.lines)
                        switched = selections()
                        if not cli_failed:
                            self.assertEqual(switched, expected_switch)
                        if label == "Claude override" and variant == "partial roles":
                            repeat = at + timedelta(minutes=1)
                            refused = quota_alert.blocked([self.note(1)], owner, repeat, selection=self.readings(repeat),
                                                         window=refusals.KnownWindow("weekly"))
                            self.assertIn(f"{owner.label} refused work for quota; assignments already use Claude",
                                          refused.lines)
                            self.assertFalse(any(line.startswith("switched to claude for ") for line in refused.lines),
                                             refused.lines)
                        if variant in ("migrate after switch", "migrate with pending switch"):
                            if label == "Claude override" and not pending:
                                saved = cast(dict[str, object], json.loads(quota_alert.STATE.read_text()))
                                switch_record = saved["switch"]
                                assert isinstance(switch_record, dict)
                                fields = cast(dict[str, object], switch_record)
                                self.assertEqual(fields["moved"], ["direct"])
                                _ = fields.pop("legacy_worker_keys", None)
                                _ = quota_alert.STATE.write_text(json.dumps(saved))
                            install(migrate(models_registry.ConfigurationPair(registry.read_text(), cli_path.read_text())))
                            self.assertEqual(selections(), switched)
                        model, effort = ("opus", "high") if label == same_profile else ("sonnet", "medium")
                        if label in (manual_edit, inherited_edit, same_profile):
                            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                                self.assertEqual(set_model.run("test", model, effort), 0)
                        later = at + timedelta(days=3)
                        with quota_alert.state_file() as state:
                            self.assertEqual("pending_switch" in state, pending or cli_failed)
                            outcome = quota_alert.switch_back(state, later, self.readings(later, left=100))
                            assert isinstance(outcome, quota_alert.SwitchBack)
                            self.assertNotIn("pending_switch", state)
                            fallback = state["fallback"]
                            if owed:
                                assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
                                self.assertEqual(fallback.moved, owed)
                                self.assertEqual(outcome.failed, [
                                    f"{key} (ERROR: assignment function must be one segment; got '{key}'.)" for key in owed
                                ])
                            else:
                                self.assertIsInstance(fallback, quota_alert.NoCodexQuotaFallback)
                        recovered = selections()
                        self.assertEqual(recovered, expected_switch | dict.fromkeys(restored, "codex"))
                        if label == host_override:
                            self.assertEqual(selections(cli_host=role_map.ROLE_MAP_HOST),
                                             recovered | {f"cli.{task}": "codex" for task in cli_tasks})
                        if label in (manual_edit, inherited_edit, same_profile):
                            settings = models_registry.worker_launch_settings("test", configuration=models_registry.launch_snapshot())
                            self.assertEqual((settings.kind, settings.model, settings.effort), ("claude", model, effort))
                        result = before, switched, recovered
                        if variant == "legacy":
                            baseline = result
                        elif cli_failed:
                            assert baseline is not None
                            self.assertEqual((before, recovered), (baseline[0], baseline[2]))
                        else:
                            self.assertEqual(result, baseline)
                        if label == "inherited worker defaults" and variant in ("legacy", "checked-in migration"):
                            expected_models = pair.models.replace("\ncli=codex\n", "\ncli=claude\n")
                            expected_cli = pair.cli.replace("\nfamily=codex\n", "\nfamily=claude\n")
                            self.assertEqual(registry.read_text(), expected_models)
                            self.assertEqual(cli_path.read_text(), expected_cli)


class QuotaAlertRerunTests(support.CodexRerunFixture):
    def partially_restore(self) -> None:
        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        with mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())):
            _ = quota_alert.blocked([self.note(1)], owner, self.now, selection=self.readings(self.now))

        def fail_one(editor: str, *arguments: str) -> str | None:
            if arguments == ("design_roles", "codex"):
                return "fixture registry locked"
            return self.edit_assignments(editor, *arguments)

        with mock.patch.object(quota_alert, "edit_registry", side_effect=fail_one):
            _ = self.alert(self.now + timedelta(minutes=1), left=90)
        self.assertEqual(self.read_assignments()["direct"], "codex")
        self.assertEqual(self.read_assignments()["design_roles"], "claude")

    def test_queued_claude_switch_keeps_failed_restore_keys_until_the_next_recovery(self) -> None:
        class Killed(BaseException):
            pass

        self.partially_restore()
        _ = next_moves.add_next_move("workers", 1, "claude")
        later = self.now + timedelta(minutes=2)
        with mock.patch.object(quota_alert, "_record_claude_switch", side_effect=Killed()):
            with self.assertRaises(Killed):
                _ = self.alert(later, left=0)
        _ = self.alert(later + timedelta(seconds=1), left=0)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(set(fallback.moved), {"direct", "design_roles"})
        _ = self.alert(self.now + timedelta(days=4), left=90)
        self.assertEqual({self.read_assignments()[key] for key in ("direct", "design_roles")}, {"codex"})
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)

    def test_repeat_refusal_switches_keys_restored_before_a_partial_failure(self) -> None:
        class Killed(BaseException):
            pass

        self.partially_restore()
        later = self.now + timedelta(minutes=2)
        owner = self.readings(later).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        with mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())):
            with mock.patch.object(quota_alert, "_record_claude_switch", side_effect=Killed()):
                with self.assertRaises(Killed):
                    _ = quota_alert.blocked([self.note(1)], owner, later, selection=self.readings(later))
            _ = quota_alert.blocked([self.note(1)], owner, later, selection=self.readings(later))
        self.assertEqual(self.read_assignments()["direct"], "claude")
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(set(fallback.moved), {"direct", "design_roles"})
        _ = self.alert(later + timedelta(minutes=1), left=90)
        self.assertEqual({self.read_assignments()[key] for key in ("direct", "design_roles")}, {"codex"})

    def test_restoration_reports_survive_a_stop_or_failed_journal_append(self) -> None:
        class Killed(BaseException):
            pass

        for index, fault in enumerate((Killed(), OSError("fixture journal unavailable"))):
            with self.subTest(fault=type(fault).__name__):
                at = self.now + timedelta(minutes=3 * index)
                owner = self.readings(at).selected_account
                assert isinstance(owner, agent_accounts.KnownCodexAccount)
                with mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())):
                    _ = quota_alert.blocked([self.note(1)], owner, at, selection=self.readings(at))
                before = len([row for row in moves.read_journal() if row["kind"] == "routed back"])
                later = at + timedelta(minutes=1)
                with mock.patch.object(moves, "append_routing", side_effect=fault):
                    try:
                        _ = self.alert(later, left=90)
                    except (Killed, OSError):
                        pass
                self.assertEqual(self.read_assignments()["direct"], "codex")
                _ = self.alert(later + timedelta(seconds=1), left=90)
                rows = [row for row in moves.read_journal() if row["kind"] == "routed back"]
                self.assertEqual(len(rows), before + 1)
                shown = quota_alert.notice(lambda: quota_alert.OWNER)
                assert shown is not None
                self.assertIn("Codex recovered", shown)
                self.assertIn("direct, design_roles", shown)
                _ = self.alert(later + timedelta(seconds=2), left=90)
                self.assertEqual(len([row for row in moves.read_journal() if row["kind"] == "routed back"]), before + 1)
                self.assertIsNone(quota_alert.notice(lambda: quota_alert.OWNER))

    def test_restoration_notice_is_saved_once_after_an_interrupted_successful_append(self) -> None:
        class Killed(BaseException):
            pass

        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        with mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())):
            _ = quota_alert.blocked([self.note(1)], owner, self.now, selection=self.readings(self.now))
        _ = quota_alert.notice(lambda: quota_alert.OWNER)
        append = moves.append_routing

        def append_then_stop(row: moves.RoutingEntry) -> None:
            append(row)
            raise Killed()

        later = self.now + timedelta(minutes=1)
        with mock.patch.object(moves, "append_routing", side_effect=append_then_stop):
            with self.assertRaises(Killed):
                _ = self.alert(later, left=90)
        self.assertEqual(len([row for row in moves.read_journal() if row["kind"] == "routed back"]), 1)
        self.assertIsNone(quota_alert.notice(lambda: quota_alert.OWNER))
        _ = self.alert(later + timedelta(seconds=1), left=90)
        shown = quota_alert.notice(lambda: quota_alert.OWNER)
        assert shown is not None
        self.assertEqual(shown.count("Codex recovered"), 1)
        _ = self.alert(later + timedelta(seconds=2), left=90)
        self.assertIsNone(quota_alert.notice(lambda: quota_alert.OWNER))
        self.assertEqual(len([row for row in moves.read_journal() if row["kind"] == "routed back"]), 1)

    def test_pending_switch_is_recovered_only_by_the_switching_pass_and_tells_owner_once(self) -> None:
        class Killed(BaseException):
            pass

        _ = next_moves.add_next_move("workers", 1, "claude")
        edited = False

        def edit_then_stop_on_read(editor: str, *arguments: str) -> str | None:
            nonlocal edited
            result = self.edit_assignments(editor, *arguments)
            edited = True
            return result

        def read_until_edit() -> dict[str, str]:
            if edited:
                raise Killed()
            return self.read_assignments()

        with (mock.patch.object(quota_alert, "edit_registry", side_effect=edit_then_stop_on_read),
              mock.patch.object(quota_alert, "registry_assignments", side_effect=read_until_edit)):
            with self.assertRaises(Killed):
                _ = self.alert(left=0)
        before = quota_alert.STATE.read_bytes()
        with (mock.patch.object(quota_alert, "registry_assignments", side_effect=AssertionError("a state read must not switch")),
              mock.patch.object(moves, "append_routing", side_effect=AssertionError("a state read must not journal"))):
            with quota_alert.state_file() as state:
                self.assertIn("pending_switch", state)
            self.assertIsNone(quota_alert.notice(lambda: quota_alert.OWNER))
        self.assertEqual(quota_alert.STATE.read_bytes(), before)
        _ = self.alert(self.now + timedelta(seconds=1), left=0)
        shown = quota_alert.notice(lambda: quota_alert.OWNER)
        assert shown is not None
        self.assertIn("direct, design_roles moved to Claude", shown)
        _ = self.alert(self.now + timedelta(seconds=2), left=0)
        self.assertIsNone(quota_alert.notice(lambda: quota_alert.OWNER))
        self.assertEqual(len([row for row in moves.read_journal() if row["kind"] == "routed to claude"]), 1)

    def test_old_workers_requests_share_one_role_read_per_pass(self) -> None:
        stamp = self.now.isoformat()
        head = next_moves.add_next_move("workers", 1, "codex1")
        journal = moves.store_file()
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("a", encoding="utf-8") as output:
            for index in range(3):
                _ = output.write(json.dumps({"kind": "requested", "at": stamp, "tool": "codex",
                    "subject": "workers", "move_id": f"old-{index}", "cause": "auto", "why": f"auto: entry-{index}",
                    "from": "codex2", "to": "codex3", "window": "weekly"}) + "\n")
        with mock.patch.object(accounts, "read_role_map", wraps=accounts.read_role_map) as read_role:
            _ = quota_alert.run_workers_next_moves(self.readings(self.now), self.now)
        self.assertEqual(read_role.call_count, 1)
        self.assertEqual(next_moves.read_next_moves(), (head,))

    def test_stopped_claude_switch_recovers_fallback_and_journals_once(self) -> None:
        class Killed(BaseException):
            pass

        note = self.note(1)
        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        stamp = self.now.isoformat(timespec="seconds")
        hold = quota_alert.ScheduledMoveHold(self.now + timedelta(days=2))
        destination = next_moves.ClaudeWorkersTarget("claude4")
        changed = False

        def edit_then_stop_on_read(editor: str, *arguments: str) -> str | None:
            nonlocal changed
            result = self.edit_assignments(editor, *arguments)
            changed = True
            return result

        def read_until_edit() -> dict[str, str]:
            if changed:
                raise Killed()
            return self.read_assignments()

        with (mock.patch.object(quota_alert, "edit_registry", side_effect=edit_then_stop_on_read),
              mock.patch.object(quota_alert, "registry_assignments", side_effect=read_until_edit)):
            with self.assertRaises(Killed), quota_alert.state_file() as state:
                _ = quota_alert.switch_to_claude(state, note, stamp, owner, hold=hold,
                    why="auto: rerun-entry", claude_account=destination)
        self.assertEqual(self.read_assignments()["direct"], "claude")
        with quota_alert.state_file() as state:
            _ = quota_alert.switch_to_claude(state, note, (self.now + timedelta(minutes=1)).isoformat(),
                owner, hold=hold, why="auto: rerun-entry", claude_account=destination)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            self.assertIsInstance(fallback, quota_alert.AccountCodexQuotaFallback)
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual((fallback.owner, fallback.at, fallback.moved, fallback.hold),
                             (owner, stamp, ("direct", "design_roles"), hold))
            self.assertEqual(fallback.claude_account, destination)
            _ = quota_alert.switch_to_claude(state, note, stamp, owner, hold=hold,
                why="auto: rerun-entry", claude_account=destination)
        routing = [row for row in moves.read_journal() if row["kind"] == "routed to claude"]
        self.assertEqual(len(routing), 1)
        self.assertEqual((routing[0]["fallback_at"], routing[0]["moved"], routing[0]["why"]),
                         (stamp, ["direct", "design_roles"], "auto: rerun-entry"))
        self.assertEqual(routing[0].get("claude_account"), "claude4")

        with (self.subTest(registry="canonical worker profiles"),
              tempfile.TemporaryDirectory(dir=self.root) as directory):
            registry = Path(directory) / "models.conf"
            self.assertTrue(registry.resolve().is_relative_to(self.root.resolve()))
            canonical = "[roles]\nworker.implement.model=codex:sol:high\n"
            _ = registry.write_text(canonical)
            with (mock.patch.dict(os.environ, {"CONF_DIR": directory, "MODELS_CONFIG_FILE": str(registry)}),
                  mock.patch.object(quota_alert, "registry_assignments", new=registry_assignments),
                  mock.patch.object(role_map, "write_role_map", wraps=role_map.write_role_map) as write_route,
                  quota_alert.state_file() as state):
                outcome = quota_alert.switch_to_claude(state, note, stamp, owner, hold=hold,
                    why="auto: rerun-entry", claude_account=destination)
            write_route.assert_not_called()
            self.assertEqual(outcome, quota_alert.NoWorkOnCodex(note.label))
            self.assertEqual(registry.read_text(), canonical)

    def test_failed_restore_keeps_only_failed_keys_for_the_next_pass(self) -> None:
        class Killed(BaseException):
            pass

        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        stamp = self.now.isoformat(timespec="seconds")
        with quota_alert.state_file() as state:
            _ = quota_alert.switch_to_claude(state, self.note(1), stamp, owner)
        later = self.now + timedelta(hours=1)
        readings = self.readings(later, left=100)

        def fail_one(editor: str, *arguments: str) -> str | None:
            if arguments == ("design_roles", "codex"):
                return "fixture registry locked"
            return self.edit_assignments(editor, *arguments)

        with mock.patch.object(quota_alert, "edit_registry", side_effect=fail_one):
            with quota_alert.state_file() as state:
                _ = quota_alert.switch_back(state, later, readings)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            self.assertIsInstance(fallback, quota_alert.AccountCodexQuotaFallback)
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual((fallback.at, fallback.moved), (stamp, ("design_roles",)))
        self.assertEqual(self.read_assignments()["direct"], "codex")
        self.assertEqual(self.read_assignments()["design_roles"], "claude")
        with mock.patch.object(quota_alert, "registry_assignments", side_effect=Killed()):
            with self.assertRaises(Killed), quota_alert.state_file() as state:
                _ = quota_alert.switch_back(state, later + timedelta(seconds=1), readings)
        with mock.patch.object(quota_alert, "edit_registry", side_effect=self.edit_assignments) as edit:
            with quota_alert.state_file() as state:
                _ = quota_alert.switch_back(state, later + timedelta(minutes=1), readings)
        edit.assert_called_once_with("agents_set_assignment", "design_roles", "codex")
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)
        self.assertEqual(self.read_assignments()["design_roles"], "codex")
        routing = [row for row in moves.read_journal()
                   if row["kind"] == "routing not restored" or row["kind"] == "routed back"]
        self.assertEqual([row["kind"] for row in routing], ["routing not restored", "routed back"])
        self.assertEqual([row["fallback_at"] for row in routing], [stamp, stamp])

    def test_stopped_workers_request_retries_same_move_before_consuming_queue(self) -> None:
        class Killed(BaseException):
            pass

        for stopped_at in ("before role", "after role", "unit start", "historical target"):
            with self.subTest(stopped_at=stopped_at):
                role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "fixture reset", self.now.isoformat()))
                head = next_moves.add_next_move("workers", 1, "codex3")
                readings = self.readings(self.now, left=1, spare_accounts=((3, 80, "0"),))
                report = Report("Codex", quotas=[Quota("Weekly", 20, self.now + timedelta(days=2))], credit_balance="0")
                unit_can_start = stopped_at != "unit start"
                commands: list[list[str]] = []

                def start(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    del options
                    self.assertIn(command[0], ("systemctl", "systemd-run"))
                    commands.append(command)
                    code = 1 if command[0] == "systemctl" or not unit_can_start else 0
                    return subprocess.CompletedProcess(command, code, "", "fixture unit start failed" if code else "")

                with (mock.patch.object(accounts, "swap", wraps=support.REAL_SWAP),
                      mock.patch.object(accounts, "_codex_live", return_value=report),
                      mock.patch.object(accounts, "_launch_worker_moves", wraps=support.REAL_LAUNCH_WORKER_MOVES) as launch,
                      mock.patch.object(shutil, "which", return_value="/fixture/systemd-run"),
                      mock.patch.object(subprocess, "run", side_effect=start),
                      mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process"))):
                    if stopped_at == "unit start":
                        _ = quota_alert.run_workers_next_moves(readings, self.now)
                        self.assertEqual([command[0] for command in commands], ["systemctl", "systemd-run"])
                    else:
                        boundary = "swap" if stopped_at == "before role" else "_launch_worker_moves"
                        with mock.patch.object(accounts, boundary, side_effect=Killed()):
                            with self.assertRaises(Killed):
                                _ = quota_alert.run_workers_next_moves(readings, self.now)
                    requested = [row for row in moves.read_moves() if row["kind"] == "requested"
                                 and row["why"] == f"auto: {head.id}"]
                    self.assertEqual(len(requested), 1)
                    self.assertEqual(requested[0].get("scope"), "group")
                    original_move_id = requested[0]["move_id"]
                    if stopped_at == "historical target":
                        configuration = accounts.accounts_config_file()
                        saved = cast(dict[str, object], json.loads(configuration.read_text()))
                        saved["home_cutovers"] = [{"at": (self.now + timedelta(days=1)).isoformat(),
                                                   "label": "codex3", "login": "historical@example.invalid"}]
                        _ = configuration.write_text(json.dumps(saved))
                        path = moves.store_file()
                        rows = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
                        for row in rows:
                            if row["kind"] == "requested" and row["move_id"] == original_move_id:
                                row["to"] = "~/.codex"
                        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    self.assertEqual(role_map.read_role_map().workers, "codex1" if stopped_at == "before role" else "codex3")
                    self.assertEqual(next_moves.read_next_moves(), (head,))
                    self.assertEqual([row for row in moves.read_moves() if row["move_id"] == original_move_id], requested)
                    unit_can_start = True
                    commands.clear()
                    launch.reset_mock()
                    _ = quota_alert.run_workers_next_moves(readings, self.now + timedelta(seconds=1))
                    launch.assert_called_once_with("codex3", f"auto: {head.id}", cause="auto", user_command=False)
                    self.assertEqual([command[0] for command in commands], ["systemctl", "systemd-run"])
                    self.assertEqual(role_map.read_role_map().workers, "codex3")
                    self.assertEqual(next_moves.read_next_moves(), (head,))
                    self.assertEqual([row for row in moves.read_moves() if row["move_id"] == original_move_id], requested)
                    moved = accounts.move_workers("codex3", follow_role=True)
                    self.assertIsInstance(moved, accounts.GroupMoveStarted)
                    confirmed = [row for row in moves.read_moves() if row["kind"] == "confirmed"
                                 and row["move_id"] == original_move_id]
                    self.assertEqual(len(confirmed), 1)
                    with mock.patch.object(accounts, "swap", side_effect=AssertionError("finished move repeated")):
                        _ = quota_alert.run_workers_next_moves(readings, self.now + timedelta(seconds=2))
                        _ = quota_alert.run_workers_next_moves(readings, self.now + timedelta(seconds=3))
                    self.assertEqual(next_moves.read_next_moves(), ())
                    requested = [row for row in moves.read_moves() if row["kind"] == "requested"
                                 and row["why"] == f"auto: {head.id}"]
                    self.assertEqual({row["move_id"] for row in requested}, {original_move_id})



class NoWorkerModeReadTests(unittest.TestCase):
    def test_only_a_saved_true_mode_reads_as_on(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": folder})))
        state = Path(folder) / "quota_alert.json"
        self.assertFalse(quota_state.no_worker_mode())
        for text, expected in (("not json", False), ('{"episodes": {}}', False),
                               ('{"episodes": {}, "no_worker_mode": false}', False),
                               ('{"episodes": {}, "no_worker_mode": true}', True)):
            with self.subTest(text=text):
                _ = state.write_text(text)
                self.assertEqual(quota_state.no_worker_mode(), expected)


if __name__ == "__main__":
    _ = unittest.main()
