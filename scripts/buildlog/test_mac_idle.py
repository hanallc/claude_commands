"""Check idle Mac repairs with private records and fixed clocks."""

from __future__ import annotations

from scripts.lib.process_supervisor import launch as launch_process

import fcntl
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import closing, contextmanager, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo


from scripts.buildlog import index
from scripts.build_hold.build_hold_test_support import fixture_hold_words
from scripts.buildlog import mac_idle, mac_idle_alert, machine_watch
from scripts.mac_test import eligibility, offload, mac_test
from scripts.build_queue import admission_protocol as wire, admission_client, mac_install_hold
from scripts.build_queue.admission_test_support import BUILD_QUEUE_ADDRESS, BUILD_QUEUE_HOLDER, AdmissionFixture, caller_admission
from scripts.buildlog.mac_idle_test_support import UNRECORDED_WORDS, write_idle_alert
from scripts.buildlog.mac_idle_test_support import NotificationGuardedTestCase, NotificationTransportBlocked, PrivateSenderAcceptance, private_sender_acceptance
from scripts.build_targets import target_config
from scripts.direct import step_record
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture, fake_memory_readings, memory_gate_shell_environment
from scripts.message import send
from scripts.buildlog.test_index import use_test_log
from scripts.direct.verify_mac_memory_retry_test_support import VerifyMacMemoryRetryFixture
from scripts.lib.process_group import send_process_group
from scripts.production import duty_alert, hold_words

use_test_log()
REAL_NOTIFY_OUTAGE = mac_idle.notify_outage
REAL_PUSH_OUTAGE = mac_idle.push_outage
REAL_SUBPROCESS_RUN = subprocess.run
REAL_SUBPROCESS_POPEN = subprocess.Popen


@final
class MacIdleTests(NotificationGuardedTestCase):
    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.paths = mac_idle.MacIdlePaths(Path(), Path(), Path())
        self.call = mac_idle.VerifyCall("", 1, "", "", "")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = mac_idle.MacIdlePaths(self.root / "watch", self.root / "mac", self.root / "buildlog/admission",
                                        self.root / "proc")
        self.enterContext(mock.patch.dict(os.environ, {
            **fake_memory_readings(self.root),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "VERIFY_STEPS_DIR": str(self.root / "steps"),
            "VERIFY_PROC_ROOT": str(self.paths.proc),
            "MAC_IDLE_STATE_DIR": str(self.paths.state),
            "MAC_TEST_STATE_DIR": str(self.paths.mac_state),
            "MAC_TEST_CONFIG": str(self.root / "mac_test.conf"),
            "CONF_DIR": str(self.root),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "BUILD_HOLD_DIR": str(self.root / "holds"),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "UNIT_RUN_DIR": str(self.root / "unit"),
        }))
        _ = write_config_fixture(self.root / "mac_test.conf",
                                 "alert_seconds=180\nstale_seconds=300\n")
        _ = write_config_fixture(self.root / "build_targets.conf")
        self.paths.proc.mkdir()
        self.paths.mac_state.mkdir()
        self.paths.admission.mkdir(parents=True)
        self.call = mac_idle.VerifyCall("v-call", 123, "456", str(self.root / "repo"), "sample",
                                        updated="1970-01-01T00:16:40Z")
        self.process(123, 1, "456", ("bash", "/repo/scripts/direct/verify.sh", "test", "sample"))
        self.process(122, 1, "455", ("claude",))
        self.process(124, 123, "457", ("bash", "-c", "step"),
                     {"BUILDLOG_CALL_ID": self.call.call_id})
        _ = write_config_fixture(self.root / "build_admission.conf", "min_pass_gap_seconds=0\n")
        self.admission = caller_admission(self, self.root, dict(os.environ))
        _ = self.admission.occupy_host()
        with self.admission.loop_turn():
            self.admission.free(0)
            owner = self.admission.fixture_owner(124, "457")
            request = self.admission.request(owner=owner, since=100)
            _ = self.admission.server.handle_request(request)
        mac_idle.write_record(self.paths.state / "idle.json", {"since": 1000})
        self.step()
        _ = self.enterContext(mock.patch.object(mac_idle, "notify_outage", return_value=True))
        _ = self.enterContext(mock.patch.object(mac_test, "run_gh", return_value=mac_test.GhAnswer("[]")))

    def step(self, kind: str = "test", state: step_record.StepState = step_record.StepState.WAITING_HOLD,
             mac_allowed: bool = True, updated: str = "1970-01-01T00:16:40Z") -> None:
        step_record.write(step_record.StepRecord(
            self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), kind,
            step_record.NamedPackage(self.call.package) if kind == "test" else step_record.WorkspacePackages(),
            step_record.AnyTarget(("mac", "natedev"), ("mac",)) if mac_allowed else step_record.NatedevOnly("Linux only"),
            state, updated))

    def process(self, pid: int, parent: int, start: str, argv: tuple[str, ...], env: dict[str, str] | None = None) -> None:
        path = self.paths.proc / str(pid)
        path.mkdir(exist_ok=True)
        fields = ["S", str(parent), *(["0"] * 17), start]
        _ = (path / "stat").write_text(f"{pid} (test) " + " ".join(fields))
        _ = (path / "cmdline").write_bytes(b"\0".join(word.encode() for word in argv))
        _ = (path / "environ").write_bytes(b"\0".join(f"{key}={value}".encode() for key, value in (env or {}).items()))
        cwd = path / "cwd"
        cwd.unlink(missing_ok=True)
        cwd.symlink_to(self.root)

    def rows(self) -> list[dict[str, object]]:
        """Read Mac idle cases from the shared build log."""
        records = [cast(dict[str, object], json.loads(line)) for path in (self.root / "buildlog").glob("*/*.jsonl")
                   for line in path.read_text().splitlines()]
        return [row for row in records if row.get("kind") == "mac_idle"]

    def two_passes(self) -> None:
        mac_idle.watch_once(self.paths, 1180)
        mac_idle.watch_once(self.paths, 1240)

    def watch(self, now: float) -> None:
        """Run one pass: the Mac idle watch, then the machine watch rule for the Mac."""
        mac_idle.watch_once(self.paths, now)
        machine_watch.watch_machine(target_config.configured_ssh_target("mac"),
                                    machine_watch.WatchPaths(self.root / "machine-watch", self.paths), now,
                                    conf.read("build_targets"))

    def push_at(self, since: float = 1000) -> float:
        delay = conf.read(self.root / "build_targets.conf").value(
            "excluded_notice_seconds.mac", conf.positive_whole_seconds, host_override=conf.HostOverride.IGNORED)
        return since + delay

    def forget_outage(self) -> None:
        """Remove the saved idle reading and the saved push mark, so the next pass starts a new outage."""
        (self.paths.state / "alert.json").unlink(missing_ok=True)
        (self.root / "machine-watch/mac.json").unlink(missing_ok=True)

    def pushed(self) -> bool:
        saved = machine_watch.read_notice(self.root / "machine-watch/mac.json")
        return not isinstance(saved, machine_watch.NoSavedNotice) and saved["sent"]

    def mark(self, name: str) -> bool:
        """Read the builds message mark from the idle reading and the push mark from the machine watch."""
        return self.pushed() if name == "pushed" else bool(mac_idle.read_record(self.paths.state / "alert.json")[name])

    def test_alert_waits_for_the_call_limit_and_restarts_after_a_state_change(self) -> None:
        self.hooked_waiter()
        state = step_record.state_path(self.call.call_id)
        _ = state.write_text("waiting_hold\n")
        os.utime(state, (1596, 1596))
        limit = mac_idle_alert.read_idle_config().alert_seconds
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as outage, \
             mock.patch.object(mac_idle, "push_outage", return_value=True) as push, \
             mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as repair:
            mac_idle.watch_once(self.paths, 1600)
            outage.assert_not_called()
            push.assert_not_called()
            repair.assert_not_called()
            self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["waiting"], 0)
            self.assertEqual(self.rows(), [])

            _ = state.write_text("on_natedev\n")
            os.utime(state, (1600, 1600))
            mac_idle.watch_once(self.paths, 1600)
            _ = state.write_text("waiting_mac\n")
            os.utime(state, (1600, 1600))
            mac_idle.watch_once(self.paths, 1596 + limit)
            outage.assert_not_called()
            push.assert_not_called()
            repair.assert_not_called()

            mac_idle.watch_once(self.paths, 1600 + limit + 1)
            outage.assert_called_once()
            push.assert_not_called()
            repair.assert_called_once()
            self.assertEqual([row["cause"] for row in self.rows()], ["idle_with_waiter"])

    def test_state_rewrite_keeps_the_first_seen_wait_start(self) -> None:
        state = step_record.state_path(self.call.call_id)
        _ = state.write_text("waiting_mac\n")
        os.utime(state, (1596, 1596))
        limit = mac_idle_alert.read_idle_config().alert_seconds
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as outage, \
             mock.patch.object(mac_idle, "push_outage", return_value=True):
            mac_idle.watch_once(self.paths, 1600)
            outage.assert_not_called()
            now = 1596 + limit + 1
            _ = state.write_text("waiting_mac\n")
            os.utime(state, (now - 10, now - 10))
            mac_idle.watch_once(self.paths, now)
        outage.assert_called_once()
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["waiting"], 1)

    def test_call_that_leaves_the_waiting_set_starts_a_new_wait(self) -> None:
        state = step_record.state_path(self.call.call_id)
        _ = state.write_text("waiting_hold\n")
        os.utime(state, (1596, 1596))
        limit = mac_idle_alert.read_idle_config().alert_seconds
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as outage, \
             mock.patch.object(mac_idle, "push_outage", return_value=True):
            mac_idle.watch_once(self.paths, 1600)
            _ = state.write_text("on_mac\n")
            os.utime(state, (1601, 1601))
            mac_idle.watch_once(self.paths, 1601)
            now = 1600 + limit + 1
            _ = state.write_text("waiting_mac\n")
            os.utime(state, (now - 4, now - 4))
            mac_idle.watch_once(self.paths, now)
            outage.assert_not_called()
            self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["waiting"], 0)
            mac_idle.watch_once(self.paths, now - 4 + limit + 1)
        outage.assert_called_once()

    def test_alert_counts_only_calls_past_the_limit(self) -> None:
        self.waiting_steps(2)
        self.step(updated=datetime.fromtimestamp(1596, timezone.utc).isoformat())
        with mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
             mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send, \
             mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
            mac_idle.watch_once(self.paths, 1600)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["waiting"], saved["cause"], saved["detail"]), (1, "free", ""))
        messages = [cast(str, call.args[0]) for call in send.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertIn("1 step waits for the Mac", messages[0])
        self.assertIn("pid 125", messages[0])
        self.assertNotIn("pid 123", messages[0])
        self.assertNotIn("disk", messages[0])
        push.assert_not_called()
        self.assertEqual([row["call_id"] for row in self.rows()], ["waiting-125"])

    def test_outage_message_keeps_its_line_when_the_mac_state_changes_after_the_reading(self) -> None:
        saved = mac_idle_alert.read_alert(write_idle_alert(self.paths.state, 1600))
        assert isinstance(saved, dict)
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send:
            self.assertTrue(REAL_NOTIFY_OUTAGE(self.paths, saved, 1600, (), {}, mac_idle.AdmissionWaiters([])))
        self.assertTrue(cast(str, send.call_args.args[0]).startswith("MAC BLOCKED by research"))

    def test_unparseable_wait_time_still_alerts(self) -> None:
        self.step(updated="invalid-time")
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as outage, \
             mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
            mac_idle.watch_once(self.paths, 1600)
        outage.assert_called_once()
        push.assert_not_called()
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["waiting"], 1)

    def test_tree_writing_lint_wait_is_local_and_next_judgment_counts_again(self) -> None:
        verify = mac_idle.SCRIPTS / "direct/verify.sh"
        source = verify.read_text()
        functions: list[str] = []
        for name in ("publish_step_state", "step_state", "step_writes_tree", "finish_step_token", "run", "run_step",
                     "wait_for_verify_child", "wait_for_verify_step_group"):
            start = source.index(f"\n{name}() {{") + 1
            end = source.index("\n}\n", start) + 2
            functions.append(source[start:end])
        script = "\n".join(functions) + r'''
set -uo pipefail
STEP_RECORD_ACTIVE=1; STEP_RUNS_ON=any_target; CMD=lint
TOKEN_USED=0; TOKEN_HELD=0; TOKEN_WAITED=0; LINT_LEFT_QUEUE_STATUS=75
STEP_RECORD_PATH=$TEST_RECORD
STEP_STATE_PATH=${TEST_RECORD%.json}.state
STEP_RECORD_TEXT=$(< "$STEP_RECORD_PATH")
buildlog_step_compiles() { return 0; }
route_compiling_step() {
    STEP_RAN_ON_MAC=0
    step_state waiting_hold
    cp "$TEST_RECORD" "$TEST_REPO/$stage.route"
    if [[ -f "$STEP_STATE_PATH" ]]; then
        cp "$STEP_STATE_PATH" "$TEST_REPO/$stage.route.state"
    fi
}
run_once() {
    step_state waiting_hold
    cp "$TEST_RECORD" "$TEST_REPO/$stage.memory"
    if [[ -f "$STEP_STATE_PATH" ]]; then
        cp "$STEP_STATE_PATH" "$TEST_REPO/$stage.memory.state"
    fi
    return 0
}
for stage in mend fmt fix judgment; do
    case "$stage" in
        mend) run cargo mend --fix ;;
        fmt) run cargo +nightly fmt ;;
        fix) run cargo clippy --fix ;;
        judgment) run cargo clippy -- -D warnings ;;
    esac || exit $?
done
'''
        Path(self.call.repo).mkdir()
        result = subprocess.run(["bash", "-c", script], env={**os.environ,
            "PY": str(mac_idle.SCRIPTS / "lib/py"), "STEP_RECORD_SCRIPT": str(verify.with_name("step_record.py")),
            "BUILDLOG_CALL_ID": self.call.call_id, "TEST_REPO": self.call.repo,
            "TEST_RECORD": str(step_record.record_path(self.call.call_id))},
            capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        live = mac_idle.processes(self.paths.proc)
        for stage in ("mend", "fmt", "fix", "judgment"):
            for wait in ("route", "memory"):
                with self.subTest(stage=stage, wait=wait):
                    snapshot = Path(self.call.repo) / f"{stage}.{wait}"
                    _ = step_record.record_path(self.call.call_id).write_bytes(snapshot.read_bytes())
                    state_snapshot = Path(str(snapshot) + ".state")
                    state = step_record.state_path(self.call.call_id)
                    if state_snapshot.exists():
                        _ = state.write_bytes(state_snapshot.read_bytes())
                        os.utime(state, (1000, 1000))
                    else:
                        state.unlink(missing_ok=True)
                    record = step_record.read(self.call.call_id)
                    self.assertIsInstance(record, step_record.StepRecord)
                    assert isinstance(record, step_record.StepRecord)
                    if stage == "judgment":
                        self.assertIsInstance(record.runs_on, step_record.AnyTarget)
                        self.assertEqual(len(mac_idle.waiting_calls(self.paths, live)), 1)
                        mac_idle.call_path(self.paths, self.call.call_id).with_suffix(".cases").unlink(missing_ok=True)
                        with (mock.patch.object(mac_idle, "record_case") as report,
                              mock.patch.object(mac_idle, "notify_build_queue", return_value=True)):
                            mac_idle.watch_once(self.paths, 1180)
                        self.assertTrue(report.called)
                    else:
                        self.assertIsInstance(record.runs_on, step_record.NatedevOnly)
                        self.assertEqual(mac_idle.waiting_calls(self.paths, live), ())
                        with mock.patch.object(mac_idle, "notify_build_queue") as send:
                            mac_idle.watch_once(self.paths, 1180)
                        send.assert_not_called()
                        self.assertEqual(self.rows(), [])
    def test_blocked_mac_reports_three_waiting_steps_after_three_minutes(self) -> None:
        self.block()
        self.waiting_steps(3)
        with mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), mock.patch.object(subprocess, "run", side_effect=[
            subprocess.CompletedProcess[str]([], 0, "SENT: socket", ""),
            subprocess.CompletedProcess[str]([], 0, "SENT: socket", "")]) as run:
            mac_idle.watch_once(self.paths, 1180)
            mac_idle.watch_once(self.paths, 1600)
            mac_idle.watch_once(self.paths, 1660)
            run.assert_called_once()
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved.get("state"), saved.get("cause"), saved.get("holder"), saved.get("waiting")),
                         ("idle", "blocked", "research", 3))
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--to") + 1], BUILD_QUEUE_ADDRESS)
        self.assertIn("wait memory", command[command.index("--text") + 1])
        self.assertNotIn("user", command)

    def waiting_steps(self, total: int) -> None:
        for pid in range(125, 125 + total - 1):
            self.process(pid, 1, str(pid), ("bash", "step"))
            step_record.write(step_record.StepRecord(
                f"waiting-{pid}", pid, str(pid), Path(self.call.repo), "test", step_record.NamedPackage("sample"),
                step_record.AnyTarget(("mac", "natedev"), ("mac",)), step_record.StepState.WAITING_HOLD, "1970-01-01T00:16:40Z"))

    def claim(self, *, working: bool = False, remote: bool = True, work_idle_since: float = 1000,
              name: str = "research", since: float = 900) -> Path:
        row: dict[str, object] = {"claim_id": f"claim-{name}", "episode": f"episode-{name}",
            "attempt": "fixture-attempt", "submitting_session": "research",
            "pid": os.getpid(), "proc_start": "ended-owner", "what": "P15 F11 L0 run",
            "worktree": str(self.root / name), "since": datetime.fromtimestamp(since, timezone.utc).isoformat(),
            "holder_session": "research"}
        if remote:
            row["remote_host"] = "mac"
            self.process(199, 1, "999", ("python3", "claim-holder"))
            row["pid"], row["proc_start"] = 199, "999"
        if not working:
            row["idle_since"] = "2026-10-31T07:50:00-04:00"
            row["work_idle_since"] = datetime.fromtimestamp(work_idle_since, timezone.utc).isoformat()
        path = self.paths.mac_state / "claims" / (name + ".json")
        mac_idle.write_record(path, row)
        return path

    def test_block_wins_over_an_idle_claim_but_work_ends_the_outage(self) -> None:
        self.waiting_steps(3)
        _ = self.claim()
        self.block(detail="research run")
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
            mac_idle.watch_once(self.paths, 1180)
            saved = mac_idle.read_record(self.paths.state / "alert.json")
            self.assertEqual((saved["state"], saved["cause"]), ("idle", "blocked"))
            notify.assert_called_once()
            push.assert_not_called()
            _ = self.claim(working=True)
            mac_idle.watch_once(self.paths, 1240)
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["state"], "busy")
        self.assertFalse((self.paths.state / "idle.json").exists())

    def unreachable(self) -> None:
        _ = (self.paths.mac_state / "unreachable_until").write_text("10000000")

    def begin_outage(self, since: float = 1000) -> None:
        self.unreachable()
        mac_idle.watch_once(self.paths, since)

    def test_watch_releases_the_lock_while_a_duplicate_descriptor_is_open(self) -> None:
        lock_path = self.paths.state / "watch.lock"
        alert = self.paths.state / "alert.json"
        flock = fcntl.flock
        inherited: list[int] = []

        def keep_descriptor(lock: int | IO[str] | IO[bytes], operation: int) -> None:
            flock(lock, operation)
            descriptor = lock if isinstance(lock, int) else lock.fileno()
            if operation == fcntl.LOCK_EX | fcntl.LOCK_NB and os.path.samestat(
                    os.fstat(descriptor), lock_path.stat()):
                # A child can keep the same open file description across the end of a pass.
                duplicate = os.dup(descriptor)
                self.addCleanup(os.close, duplicate)
                inherited.append(duplicate)

        with mock.patch.object(fcntl, "flock", side_effect=keep_descriptor):
            mac_idle.watch_once(self.paths, 1180)
        self.assertEqual(len(inherited), 1)
        alert.unlink()
        self.step(state=step_record.StepState.LOCAL_NONCOMPILING)
        mac_idle.watch_once(self.paths, 1240)
        saved = mac_idle.read_record(alert)
        self.assertEqual((saved.get("written"), saved.get("waiting")), (1240, 0))

    def test_outage_starts_at_the_first_failed_reading_and_ends_on_a_good_reading(self) -> None:
        mac_idle.watch_once(self.paths, 1120)
        backoff = self.paths.mac_state / "unreachable_until"
        alert = self.paths.state / "alert.json"
        readings: list[tuple[object, object]] = []
        for now, content in ((1180, "1300"), (1240, "unreadable"), (1300, "1500"),
                             (1360, ""), (1420, "1600")):
            if content:
                _ = backoff.write_text(content)
            else:
                backoff.unlink()
            mac_idle.watch_once(self.paths, now)
            saved = mac_idle.read_record(alert)
            readings.append((saved["state"], saved["since"]))
        self.assertEqual([state for state, _ in readings],
                         ["unreachable", "unreadable", "unreachable", "idle", "unreachable"])
        self.assertEqual([since for _, since in readings[:3]], [1180, 1180, 1180])
        self.assertEqual(readings[-1][1], 1420)

    def test_legacy_outage_clock_starts_again_at_the_next_failed_reading(self) -> None:
        alert = self.paths.state / "alert.json"
        mac_idle.write_record(alert, {"version": 1, "written": 1180, "state": "unreachable",
            "since": 1000, "changed": 1000, "waiting": 1, "cause": "", "holder": "",
            "detail": "", "until": 1500, "messaged": True})
        self.unreachable()
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify:
            mac_idle.watch_once(self.paths, 1240)
            migrated = mac_idle_alert.read_alert(alert)
            assert isinstance(migrated, dict)
            self.assertIs(migrated.get("since_first_failure"), True)
            self.assertEqual((migrated["since"], migrated["changed"], migrated["messaged"]),
                             (1240, 1240, False))
            mac_idle.watch_once(self.paths, 1300)
            self.assertEqual(mac_idle.read_record(alert)["since"], 1240)
            notify.assert_not_called()

    def test_legacy_failed_probe_alert_ends_at_the_backoff_deadline(self) -> None:
        _ = (self.paths.mac_state / "failed_probe").write_text("failed\n")
        _ = (self.paths.mac_state / "unreachable_until").write_text("1241\n")

        self.assertEqual(mac_idle.mac_work(self.paths, 1240), mac_idle.MacUnreachable(1241))
        mac_idle.watch_once(self.paths, 1240)

        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["state"], saved["until"]), ("unreachable", 1241))
        self.assertEqual(mac_idle.view_alert_line(1240, ZoneInfo("UTC")),
                         "MAC UNREACHABLE until 00:20: 1 step waits for the Mac.")
        self.assertIsNone(mac_idle.view_alert_line(1241, ZoneInfo("UTC")))
        self.assertEqual(mac_idle.mac_work(self.paths, 1241), mac_idle.FreeMac(0))
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
        self.assertIsNone(mac_idle.view_alert_line(1240, ZoneInfo("UTC")))
        _ = self.claim(working=True)
        self.assertIsInstance(mac_idle.mac_work(self.paths, 1241), mac_idle.LocalWorkOnMac)

    def test_ended_backoff_without_a_failed_probe_leaves_the_mac_free(self) -> None:
        _ = (self.paths.mac_state / "unreachable_until").write_text("1180\n")

        self.assertEqual(mac_idle.mac_work(self.paths, 1240), mac_idle.FreeMac(0))

    def test_active_mirror_busy_backoff_suppresses_the_idle_alert(self) -> None:
        mac_idle.watch_once(self.paths, 1240)
        zone = ZoneInfo("UTC")
        self.assertIn("MAC IDLE", mac_idle.view_alert_line(1240, zone) or "")
        _ = eligibility.mirror_busy_path("fixture/hana").write_text("1500")
        self.assertIsNone(mac_idle.view_alert_line(1240, zone))

        with mock.patch.object(mac_idle, "notify_outage") as notify:
            mac_idle.watch_once(self.paths, 1240)
            notify.assert_not_called()
        line = mac_idle.view_alert_line(1240, zone)
        self.assertEqual(line, "MAC IDLE WATCH: busy for fixture/hana until 00:25.")
        self.assertFalse((self.paths.state / "idle.json").exists())
        self.assertIsNone(mac_idle.view_alert_line(1500, zone))
        self.assertEqual(mac_idle.mac_work(self.paths, 1500), mac_idle.FreeMac())

    def test_mirror_busy_backoff_also_shows_with_fresh_work_and_an_outage(self) -> None:
        claim = self.claim(working=True)
        row = mac_idle.read_record(claim)
        row.update(proc_start="ended-owner", cleanup_pending=True)
        mac_idle.write_record(claim, row)
        paths = mac_test.StatePaths(self.paths.mac_state)
        with (mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacActive(1, 1)),
              mock.patch.object(mac_test, "utc_now", return_value=datetime.fromtimestamp(1180, timezone.utc))):
            self.assertTrue(mac_test.claim_watch_pass(paths, mac_test.read_config()))
        backoff = eligibility.mirror_busy_path("fixture/hana")
        _ = backoff.write_text("1500")
        zone = ZoneInfo("UTC")
        alert = "busy for fixture/hana until 00:25"

        mac_idle.watch_once(self.paths, 1240)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual(saved["state"], "busy")
        with self.subTest(state="busy"):
            self.assertEqual(mac_idle.view_alert_line(1240, zone), f"MAC IDLE WATCH: {alert}.")

        marker = self.paths.mac_state / "unreachable_until"
        _ = marker.write_text("1300")
        os.utime(marker, (1200, 1200))
        mac_idle.watch_once(self.paths, 1240)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["state"], saved["until"]), ("unreachable", 1300))
        with self.subTest(state="unreachable"):
            self.assertEqual(mac_idle.view_alert_line(1240, zone),
                             f"MAC UNREACHABLE until 00:21: 1 step waits for the Mac · {alert}.")
        backoff.unlink()
        self.assertEqual(mac_idle.view_alert_line(1240, zone),
                         "MAC UNREACHABLE until 00:21: 1 step waits for the Mac.")

    def test_running_mac_ci_takes_precedence_over_a_failed_probe_after_backoff(self) -> None:
        _ = (self.paths.mac_state / "failed_probe").write_text("1300\n")
        _ = (self.paths.mac_state / "unreachable_until").write_text("1180\n")

        with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING) as ci:
            self.assertEqual(mac_idle.mac_work(self.paths, 1179, waiting_for_mac=True),
                             mac_idle.MacUnreachable(1180))
            self.assertEqual(mac_idle.mac_work(self.paths, 1240), mac_idle.MacUnreachable(1300))
            ci.assert_not_called()
            self.assertIsInstance(mac_idle.mac_work(self.paths, 1240, waiting_for_mac=True),
                                  mac_idle.GitHubJobOnMac)
            ci.assert_called_once()

    def block(self, holder: str = "research", detail: str = "P15 F11 L0 run", *, terminal: bool = False,
              words: hold_words.HoldWords | hold_words.WordsNotRecorded = UNRECORDED_WORDS, start: float = 1000,
              behind_github_job: bool = False) -> None:
        since = datetime.fromtimestamp(start, timezone.utc)
        delivery = (mac_test.HolderQueue(holder) if terminal else
                    mac_test.RecordedSession(holder, holder))
        block = mac_test.ActiveMacBlock(holder, detail, since,
            since + timedelta(hours=4), delivery, mac_test.NO_SHOWRUNNER,
            "off_before", mac_test.FREE_MESSAGE_NOT_NEEDED, words=words)
        if behind_github_job:
            block = mac_test.PendingMacBlock(holder, detail, since, block.expires, delivery, block.showrunner,
                                             block.ci, mac_test.WAITING_ON_CI_MAC_JOB)
        mac_idle.write_record(self.paths.mac_state / "block.json", mac_test.block_record(block))

    def test_terminal_block_from_real_encoder_alerts_instead_of_becoming_unreadable(self) -> None:
        words = fixture_hold_words()
        self.block(terminal=True, words=words)
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify:
            mac_idle.watch_once(self.paths, 1180)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["state"], saved["cause"], saved["holder"]), ("idle", "blocked", "research"))
        notify.assert_called_once()
        with mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}):
            line = mac_idle.view_alert_line(1180, ZoneInfo("UTC"))
            self.assertIn(hold_words.words_line(words), line or "")

        renewed_words = replace(words, quote="Keep the Mac on hold for the next render.")
        self.block(terminal=True, words=renewed_words)
        with mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}):
            zone = ZoneInfo("UTC")
            self.assertIsNone(mac_idle.view_alert_line(1190, zone))
            mac_idle.watch_once(self.paths, 1240)
            renewed_line = mac_idle.view_alert_line(1240, zone) or ""
            self.assertIn(hold_words.words_line(renewed_words), renewed_line)
            self.assertNotIn(hold_words.words_line(words), renewed_line)

            self.block(terminal=True)
            mac_idle.watch_once(self.paths, 1300)
            self.assertIn("(P15 F11 L0 run)", mac_idle.view_alert_line(1300, zone) or "")
            self.process(125, 1, "458", ("bash", "/repo/scripts/direct/verify.sh", "test", "other"))
            step_record.write(step_record.StepRecord(
                "disk-call", 125, "458", Path(self.call.repo), "test", step_record.NamedPackage("other"),
                step_record.AnyTarget(("mac", "natedev"), ("mac",)), step_record.StepState.WAITING_HOLD,
                "1970-01-01T00:16:40Z", mac_disk_exclusions=("mac",)))
            self.block(terminal=True, detail="second render")
            self.assertIsNone(mac_idle.view_alert_line(1310, zone))
            mac_idle.watch_once(self.paths, 1360)
            self.assertIn("(second render; Mac disk exclusion)", mac_idle.view_alert_line(1360, zone) or "")

    def test_every_idle_pass_blocks_real_phone_and_showrunner_transports(self) -> None:
        for stage in ("notify_outage", "push_outage"):
            with self.subTest(stage=stage):
                self.forget_outage()
                self.begin_outage()
                other = "push_outage" if stage == "notify_outage" else "notify_outage"
                # This inner tripwire makes the regression safe even if the setUp guard is removed.
                transport = REAL_NOTIFY_OUTAGE if stage == "notify_outage" else REAL_PUSH_OUTAGE
                with mock.patch.object(mac_idle, other, return_value=True), \
                     mock.patch.object(mac_idle, stage, side_effect=transport), \
                     mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unguarded spawn")):
                    with self.assertRaises(NotificationTransportBlocked):
                        self.watch(self.push_at())

    def sender_command(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        arguments = command[2:]
        recipient = arguments.index("--to") + 1
        if arguments[recipient] == BUILD_QUEUE_ADDRESS:
            arguments[recipient] = "uds:/fixture/builds.sock"
        options = send.parse(arguments)._replace(shown_sender=send.ShownSender("Mac idle watch"))
        result = send.send(options)
        return subprocess.CompletedProcess(command, send.EXIT[result.outcome], result.outcome.upper(), result.detail)

    @contextmanager
    def outage_sender(self) -> Generator[tuple[PrivateSenderAcceptance, mock.MagicMock, mock.MagicMock]]:
        with private_sender_acceptance(self.root / "sender") as fixture, \
             mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
             mock.patch.object(mac_idle, "push_outage", return_value=True) as push, \
             mock.patch.object(subprocess, "run", side_effect=self.sender_command) as run:
            yield fixture, push, run

    def sent_keys(self, run: mock.MagicMock) -> list[str]:
        commands = [cast(list[str], call.args[0]) for call in run.call_args_list if "--key" in call.args[0]]
        return [command[command.index("--key") + 1] for command in commands]

    def check_interrupted_delivery(self, *, after_sender_record: bool) -> None:
        class Stopped(BaseException):
            pass

        def stop(*_args: object, **_kwargs: object) -> None:
            raise Stopped()

        settings = mac_idle_alert.read_idle_config()
        push_at = self.push_at()
        for stage, mark in (("notify_outage", "messaged"), ("push_outage", "pushed")):
            with self.subTest(stage=stage, after_sender_record=after_sender_record):
                self.forget_outage()
                self.begin_outage()
                other = "push_outage" if stage == "notify_outage" else "notify_outage"
                with private_sender_acceptance(self.root / stage) as fixture, \
                     mock.patch.object(mac_idle, other, return_value=True), \
                     mock.patch.object(mac_idle, stage, side_effect=REAL_NOTIFY_OUTAGE if stage == "notify_outage" else REAL_PUSH_OUTAGE), \
                     mock.patch.object(subprocess, "run", side_effect=self.sender_command):
                    target = "log" if after_sender_record else "run"
                    with mock.patch.object(send, target, side_effect=stop), self.assertRaises(Stopped):
                        self.watch(push_at)
                    fixture.end_owner()
                    self.assertEqual(fixture.count(), 1 if after_sender_record else 0)
                    self.assertIs(self.mark(mark), False)
                    current = push_at + settings.repeat_minutes * 120
                    self.watch(current)
                    self.watch(current + 60)
                    self.assertEqual(fixture.count(), 1)
                self.assertIs(self.mark(mark), True)

    def test_notification_marks_survive_stop_after_delivery_before_return(self) -> None:
        self.check_interrupted_delivery(after_sender_record=True)

    def test_stop_before_transport_retries_and_delivers_once(self) -> None:
        self.check_interrupted_delivery(after_sender_record=False)

    def test_contended_sender_never_marks_the_outage_done(self) -> None:
        for stage, mark, channel in (("notify_outage", "messaged", "message"), ("push_outage", "pushed", "push")):
            with self.subTest(stage=stage):
                self.forget_outage()
                self.begin_outage()
                other = "push_outage" if stage == "notify_outage" else "notify_outage"
                def while_held() -> None:
                    self.watch(1600)
                    self.assertIs(self.mark(mark), False)

                with private_sender_acceptance(self.root / stage, before_accept=while_held) as fixture, \
                     mock.patch.object(mac_idle, other, return_value=True), \
                     mock.patch.object(mac_idle, stage, side_effect=REAL_NOTIFY_OUTAGE if stage == "notify_outage" else REAL_PUSH_OUTAGE), \
                     mock.patch.object(subprocess, "run", side_effect=self.sender_command), redirect_stderr(io.StringIO()):
                    key = "mac-idle-showrunner-1000-1000" if channel == "message" else "mac-idle-1000"
                    options = fixture.options(channel)._replace(key=key)
                    if channel == "message":
                        options = options._replace(recipient_identity=send.LogicalRecipientIdentity("duty:build-queue-alerts"))
                    self.assertEqual(send.send(options).outcome, "sent")
                    self.watch(1660)
                    self.assertEqual(fixture.count(), 1)
                    self.assertIs(self.mark(mark), True)

    def test_restoring_subprocess_transports_cannot_bypass_notification_guard(self) -> None:
        # The script paths are inert arguments to -c, so removing the guard cannot send anything.
        for script in ("message/send.py", "production/showrunners.py"):
            with self.subTest(script=script), \
                 mock.patch.object(subprocess, "run", wraps=REAL_SUBPROCESS_RUN), \
                 mock.patch.object(subprocess, "Popen", wraps=REAL_SUBPROCESS_POPEN):
                with self.assertRaises(NotificationTransportBlocked):
                    _ = subprocess.run([sys.executable, "-c", "pass", str(mac_idle.SCRIPTS / script)],
                                       check=False, capture_output=True, text=True, timeout=30)

    def test_replacement_block_refreshes_resolved_holder_in_same_outage(self) -> None:
        self.block("research")
        mac_idle.watch_once(self.paths, 1180)
        self.block("release")
        mac_idle.watch_once(self.paths, 1240)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["since"], saved["holder"]), (1000, "release"))

    def test_huge_idle_since_is_reset_without_stopping_the_watch(self) -> None:
        mac_idle.write_record(self.paths.state / "idle.json", {"since": 10 ** 400})
        mac_idle.watch_once(self.paths, 1180)
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1180)

    def test_busy_mac_with_no_steps_never_scans_all_processes(self) -> None:
        step_record.record_path(self.call.call_id).unlink(missing_ok=True)
        _ = self.claim(working=True)
        with mock.patch.object(mac_idle, "processes", side_effect=AssertionError("unneeded proc scan")):
            mac_idle.watch_once(self.paths, 1180)
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["state"], "busy")

    def test_busy_or_young_outage_with_steps_never_scans_all_processes(self) -> None:
        self.step(updated="1970-01-01T00:15:00Z")
        with mock.patch.object(mac_idle, "processes", side_effect=AssertionError("unneeded proc scan")):
            mac_idle.watch_once(self.paths, 1100)
            saved = mac_idle.read_record(self.paths.state / "alert.json")
            self.assertEqual((saved["state"], saved["waiting"]), ("idle", 1))
            _ = self.claim(working=True)
            mac_idle.watch_once(self.paths, 1600)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["state"], saved["waiting"]), ("busy", 1))

    def test_ci_mac_work_controls_idle_alerts_only_while_steps_wait(self) -> None:
        for block_kind, job_status, steps_wait, state, cause, lookups in (
            ("ci_mac_job", "in_progress", True, "busy", "", 0),
            ("ci_job", "queued", True, "idle", "blocked", 0),
            ("", "in_progress", True, "busy", "", 3),
            ("", "completed", True, "idle", "free", 3),
            ("", "unknown", True, "idle", "free", 1),
            ("", "in_progress", False, "idle", "free", 0),
            ("active", "in_progress", True, "idle", "blocked", 0),
            ("claim", "in_progress", True, "idle", "claim_idle", 0),
            ("", "queued before running", True, "busy", "", 4),
        ):
            with self.subTest(block=block_kind, job=job_status, steps_wait=steps_wait):
                (self.paths.mac_state / "block.json").unlink(missing_ok=True)
                (self.paths.mac_state / "claims/research.json").unlink(missing_ok=True)
                (self.paths.state / "alert.json").unlink(missing_ok=True)
                mac_idle.write_record(self.paths.state / "idle.json", {"since": 1000})
                self.step()
                if not steps_wait:
                    step_record.record_path(self.call.call_id).unlink()
                if block_kind in ("ci_job", "ci_mac_job"):
                    since = datetime.fromtimestamp(1000, timezone.utc)
                    waiting = (mac_test.WAITING_ON_CI_MAC_JOB if block_kind == "ci_mac_job"
                               else mac_test.WAITING_ON_CI_JOB)
                    block = mac_test.PendingMacBlock("research", "render", since, since + timedelta(hours=4),
                        mac_test.HolderQueue("research"), mac_test.NO_SHOWRUNNER, "off_before", waiting)
                    mac_test.write_block(self.paths.mac_state / "block.json", block)
                elif block_kind == "active":
                    self.block()
                elif block_kind == "claim":
                    _ = self.claim()

                def gh(config: mac_test.MacTestConfig, *arguments: str) -> mac_test.GhResult:
                    if job_status == "unknown":
                        return mac_test.GhFailure("API unavailable")
                    if arguments[:2] == ("run", "list"):
                        status = arguments[arguments.index("--status") + 1]
                        runs = ([{"databaseId": 40 if status == "queued" else 41,
                                  "createdAt": datetime.now(timezone.utc).isoformat()}]
                                if status == "in_progress" or job_status == "queued before running" else [])
                        return mac_test.GhAnswer(json.dumps(runs))
                    status = ("queued" if arguments[2] == "40" else "in_progress"
                              if job_status == "queued before running" else job_status)
                    return mac_test.GhAnswer(json.dumps({"jobs": [{"name": config.ci_job, "status": status}]}))

                with mock.patch.object(mac_test, "run_gh", side_effect=gh) as query, \
                     mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
                     mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
                    mac_idle.watch_once(self.paths, 1600)
                saved = mac_idle.read_record(self.paths.state / "alert.json")
                self.assertEqual((saved["state"], saved["cause"]), (state, cause))
                self.assertEqual(query.call_count, lookups)
                if state == "busy":
                    notify.assert_not_called()
                    push.assert_not_called()
                    self.assertIsNone(mac_idle_alert.alert_line(self.paths.state / "alert.json", 1600, ZoneInfo("UTC")))
                elif steps_wait:
                    notify.assert_called_once()
                    push.assert_not_called()
                else:
                    notify.assert_not_called()
                    push.assert_not_called()

    def test_missing_or_bad_idle_configuration_produces_a_watch_diagnostic(self) -> None:
        self.block()
        mac_idle.watch_once(self.paths, 1180)
        read_text = Path.read_text
        config_paths = {self.root / "mac_test.conf", mac_idle.SCRIPTS.parent / "config/mac_test.conf"}
        for bad in ("", "alert_seconds=bad\n"):
            def damaged_config(path: Path, *, encoding: str = "utf-8") -> str:
                return bad if path in config_paths else read_text(path, encoding=encoding)

            with self.subTest(config=bad), mock.patch.object(Path, "read_text", autospec=True,
                                   side_effect=damaged_config), \
                 mock.patch.object(conf, "_committed_files", return_value=()):
                line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1180, ZoneInfo("UTC"))
                self.assertIn("MAC IDLE WATCH: config unreadable:", line or "")
                with self.assertRaises(mac_idle_alert.MacIdleConfigError):
                    _ = mac_test.read_config()

    def test_repair_text_uses_configured_idle_threshold(self) -> None:
        _ = write_config_fixture(self.root / "mac_test.conf", "alert_seconds=42\n")
        message = mac_idle.repair_message(self.call, "idle_with_waiter")
        self.assertIn("at least 42 seconds", message)
        self.assertNotIn("3 minutes", message)

    def test_config_changes_apply_to_live_outage_views_push_and_clear_check(self) -> None:
        self.begin_outage()
        config = self.root / "mac_test.conf"
        _ = write_config_fixture(self.root / "build_targets.conf", "excluded_notice_seconds.mac=300\n")
        _ = write_config_fixture(config, "alert_seconds=240\n"
                              + "stale_seconds=30\nrepeat_minutes=37\nsend_timeout_s=9\n")
        path = self.paths.state / "alert.json"
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
             mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            self.watch(1180)
            notify.assert_not_called()
            self.assertIsNone(mac_idle_alert.alert_line(path, 1180, ZoneInfo("UTC")))
            self.watch(1240)
            notify.assert_called_once()
            self.assertIn("MAC UNREACHABLE until", mac_idle_alert.alert_line(path, 1240, ZoneInfo("UTC")) or "")
            run.assert_not_called()
            # The watch reads the changed file on the next pass.
            _ = write_config_fixture(self.root / "build_targets.conf", "excluded_notice_seconds.mac=241\n")
            self.watch(1241)
            run.assert_called_once()
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--repeat-minutes") + 1], "37")
            self.assertEqual(run.call_args.kwargs["timeout"], 9)
        self.assertIn("no reading since", mac_idle_alert.alert_line(path, 1272, ZoneInfo("UTC")) or "")
        with mock.patch.object(time, "time", return_value=1272):
            self.assertEqual(mac_idle.main(["cleared", "--since", "999"]), 1)

    def test_ten_minutes_pushes_once_and_next_outage_uses_new_key(self) -> None:
        self.begin_outage()
        first_push = self.push_at()
        next_idle = first_push + 160
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            self.watch(first_push - 1)
            run.assert_not_called()
            self.watch(first_push)
            run.assert_called_once()
            self.watch(first_push + 60)
            run.assert_called_once()
            command = cast(list[str], run.call_args.args[0])
            for flag, value in (("--text-id", "mac_idle.unreachable"), ("--need", "blocked"), ("--key", "mac-idle-1000")):
                self.assertEqual(command[command.index(flag) + 1], value)
            self.assertEqual(command[command.index("--clears-when") + 1],
                f"{mac_idle.SCRIPTS}/lib/py {mac_idle.SCRIPTS}/buildlog/mac_idle.py cleared --since 1000")
            _ = self.claim(working=True)
            self.watch(first_push + 100)
            (self.paths.mac_state / "claims/research.json").unlink()
            self.watch(next_idle)
            self.watch(self.push_at(next_idle) - 1)
            run.assert_called_once()
            self.watch(self.push_at(next_idle))
            self.assertEqual(run.call_count, 2)
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--key") + 1], f"mac-idle-{int(next_idle)}")
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["messaged"], self.pushed()), (True, True))

    def install_hold(self, failure: str, *, alert_sent: bool = True) -> None:
        """Save the Mac install hold as the build queue does. An empty failure is an install that still runs."""
        reason = (f"{mac_install_hold.MAC_BERTH_INSTALL_FAILED}: {failure}" if failure
                  else mac_install_hold.MAC_BERTH_INSTALL_PENDING)
        _ = (self.paths.admission / mac_install_hold.MAC_BERTH_PENDING_FILE).write_text(
            mac_install_hold.MacInstallHold(reason, 900, alert_sent).file_text())

    def end_install_hold(self) -> None:
        (self.paths.admission / mac_install_hold.MAC_BERTH_PENDING_FILE).unlink()

    def machine_notices(self) -> mock.MagicMock:
        """Accept each machine watch message and record it."""
        _ = self.enterContext(mock.patch.object(duty_alert, "recipient",
                                                return_value=duty_alert.Recipient(BUILD_QUEUE_HOLDER.id)))
        return self.enterContext(mock.patch.object(machine_watch, "send_session", return_value=True))

    def test_a_failed_install_that_holds_the_mac_stops_the_idle_watch_message(self) -> None:
        self.install_hold("cargo-berth install failed during installed hook check")
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify:
            for now in (1180, 1600, 1660):
                mac_idle.watch_once(self.paths, now)
            notify.assert_not_called()
            self.assertIn("MAC IDLE", mac_idle_alert.alert_line(self.paths.state / "alert.json", 1660, ZoneInfo("UTC")) or "")
            # The Mac stays idle for another cause, so the usual wait starts when the hold ends.
            self.end_install_hold()
            mac_idle.watch_once(self.paths, 1839)
            notify.assert_not_called()
            mac_idle.watch_once(self.paths, 1840)
            mac_idle.watch_once(self.paths, 1900)
            notify.assert_called_once()

    def test_an_install_hold_after_a_sent_idle_message_permits_one_new_message(self) -> None:
        with self.outage_sender() as (fixture, _push, run):
            mac_idle.watch_once(self.paths, 1600)
            self.install_hold("no space left")
            mac_idle.watch_once(self.paths, 1660)
            self.unreachable()
            self.install_hold("")
            mac_idle.watch_once(self.paths, 1720)
            (self.paths.mac_state / "unreachable_until").unlink()
            # The Mac answers again, and the next install attempt runs for more than the usual wait.
            for now in range(1780, 2141, 60):
                mac_idle.watch_once(self.paths, now)
            self.assertEqual(fixture.count(), 1)
            self.end_install_hold()
            mac_idle.watch_once(self.paths, 2319)
            self.assertEqual(fixture.count(), 1)
            mac_idle.watch_once(self.paths, 2320)
            self.assertEqual(fixture.count(), 2)
        self.assertEqual(self.sent_keys(run), ["mac-idle-showrunner-1000-1000", "mac-idle-showrunner-1000-2140"])

    def test_an_install_hold_with_no_sent_alert_does_not_stop_the_messages(self) -> None:
        machine = self.machine_notices()
        hold = self.paths.admission / mac_install_hold.MAC_BERTH_PENDING_FILE
        failure = f"{mac_install_hold.MAC_BERTH_INSTALL_FAILED}: no space left"
        for text in (mac_install_hold.MacInstallHold(failure, 900).file_text(), failure + "\n", "pending\n", '{"reason": 1}\n'):
            with self.subTest(text=text), mock.patch.object(mac_idle, "notify_outage", return_value=True) as idle:
                machine.reset_mock()
                self.forget_outage()
                _ = hold.write_text(text)
                self.watch(1180)
                self.watch(self.push_at(1180))
                self.assertEqual((machine.call_count, idle.call_count), (1, 1))

    def test_an_older_one_line_install_hold_has_no_sent_alert(self) -> None:
        hold = self.paths.admission / mac_install_hold.MAC_BERTH_PENDING_FILE
        failure = f"{mac_install_hold.MAC_BERTH_INSTALL_FAILED}: no space left"
        _ = hold.write_text(failure + "\n")
        os.utime(hold, (900, 900))
        self.assertEqual(mac_install_hold.read_mac_install_hold(hold), mac_install_hold.MacInstallHold(failure, 900))

    def test_a_failed_install_that_holds_the_mac_stops_the_message_of_each_waiting_call(self) -> None:
        self.hooked_waiter()
        self.install_hold("no space left")
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send:
            self.two_passes()
            send.assert_not_called()
            self.assertEqual(self.rows(), [])
            self.end_install_hold()
            mac_idle.watch_once(self.paths, 1419)
            send.assert_not_called()
            mac_idle.watch_once(self.paths, 1420)
            send.assert_called_once()
        self.assertEqual([row["cause"] for row in self.rows()], ["idle_with_waiter"])

    def test_a_failed_install_that_holds_the_mac_stops_the_machine_watch_message(self) -> None:
        send = self.machine_notices()
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                send.reset_mock()
                self.forget_outage()
                if blocked:
                    self.block()
                self.install_hold("no space left")
                held_until = 3200
                for now in range(2000, held_until + 1, 60):
                    self.watch(now)
                send.assert_not_called()
                self.end_install_hold()
                self.watch(held_until + 1)
                due = int(self.push_at(held_until + 1))
                self.watch(due - 2)
                send.assert_not_called()
                self.watch(due)
                self.watch(due + 60)
                send.assert_called_once()

    def sent_outage(self) -> tuple[mock.MagicMock, mock.MagicMock, int]:
        """Start an idle outage and send its message from each watch. Return both senders and the time."""
        machine = self.machine_notices()
        idle = self.enterContext(mock.patch.object(mac_idle, "notify_outage", return_value=True))
        self.watch(1180)
        sent_at = int(self.push_at(1180))
        self.watch(sent_at)
        machine.assert_called_once()
        idle.assert_called_once()
        return machine, idle, sent_at

    def check_new_outage(self, machine: mock.MagicMock, idle: mock.MagicMock, start: int) -> None:
        """An ended outage permits one new message from each watch."""
        self.watch(start)
        self.watch(start + 180)
        self.assertEqual(idle.call_count, 2)
        machine.assert_called_once()
        self.watch(int(self.push_at(start)))
        self.assertEqual((machine.call_count, idle.call_count), (2, 2))

    def test_a_github_job_does_not_end_the_idle_outage(self) -> None:
        machine, idle, sent_at = self.sent_outage()
        for start in (sent_at + 60, sent_at + 1500):
            with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
                for now in (start, start + 60):
                    self.watch(now)
                    self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["state"], "busy")
            for now in range(start + 120, start + 1000, 60):
                self.watch(now)
        self.assertEqual((machine.call_count, idle.call_count), (1, 1))

    def test_a_younger_step_continues_the_idle_outage(self) -> None:
        machine, idle, sent_at = self.sent_outage()
        left_at = sent_at + 60
        step_record.record_path(self.call.call_id).unlink()
        self.call = replace(self.call, call_id="younger-call")
        self.step(updated=datetime.fromtimestamp(left_at, timezone.utc).isoformat())
        self.watch(left_at)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["waiting"], saved["all_waiting"]), (0, 1))
        with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
            self.watch(left_at + 60)
        for now in range(left_at + 120, left_at + 1200, 60):
            self.watch(now)
        self.assertEqual((machine.call_count, idle.call_count), (1, 1))

    def test_a_younger_disk_excluded_step_continues_the_disk_outage(self) -> None:
        waiting = mac_idle.waiting_calls

        def disk_excluded(paths: mac_idle.MacIdlePaths, live: dict[int, mac_idle.LiveProcess]) -> tuple[mac_idle.VerifyCall, ...]:
            return tuple(replace(call, local_reason="disk") for call in waiting(paths, live))

        _ = self.enterContext(mock.patch.object(mac_idle, "waiting_calls", side_effect=disk_excluded))
        _, idle, sent_at = self.sent_outage()
        step_record.record_path(self.call.call_id).unlink()
        self.call = replace(self.call, call_id="younger-call")
        self.step(updated=datetime.fromtimestamp(sent_at + 60, timezone.utc).isoformat())
        for now in range(sent_at + 60, sent_at + 600, 60):
            self.watch(now)
        idle.assert_called_once()

    def test_the_first_idle_message_waits_for_a_full_interval_after_recovery(self) -> None:
        alert = self.paths.state / "alert.json"
        backoff = self.paths.mac_state / "unreachable_until"
        for cause, loss, busy in (
                ("free", "30000", ""), ("claim_idle", "30000", ""), ("blocked", "invalid", ""),
                ("claim_idle", "30000", "mirror"), ("claim_idle", "30000", "github"), ("disk", "30000", "")):
            with self.subTest(cause=cause, busy=busy), \
                 mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
                 mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send:
                self.forget_outage()
                mac_idle.write_record(self.paths.state / "idle.json", {"since": 1000})
                if cause == "claim_idle":
                    _ = self.claim()
                elif cause == "blocked":
                    self.block()
                elif cause == "disk":
                    step_record.write(step_record.StepRecord(
                        self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), "test",
                        step_record.NamedPackage(self.call.package), step_record.NatedevOnly("disk"),
                        step_record.StepState.WAITING_MAC, self.call.updated))
                mac_idle.watch_once(self.paths, 1000)
                self.assertEqual(mac_idle.read_record(alert)["cause"], cause)
                if busy == "github":
                    self.forget_outage()
                _ = backoff.write_text(loss)
                mac_idle.watch_once(self.paths, 1120)
                mac_idle.watch_once(self.paths, 1300)
                backoff.unlink()
                send.reset_mock()
                recovered = 1000 + 389 * 60 if cause == "free" else 1600
                if busy == "mirror":
                    _ = eligibility.mirror_busy_path("fixture/hana").write_text("1640")
                if busy == "github":
                    (self.paths.mac_state / "claims/research.json").unlink()
                    with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
                        mac_idle.watch_once(self.paths, recovered)
                    _ = self.claim()
                else:
                    mac_idle.watch_once(self.paths, recovered)
                if busy:
                    self.assertEqual(mac_idle.read_record(alert)["state"], "busy")
                    mac_idle.watch_once(self.paths, recovered + 60)
                mac_idle.watch_once(self.paths, recovered + 179)
                send.assert_not_called()
                self.assertIsNone(mac_idle.view_alert_line(recovered + 179, user_zone()))
                mac_idle.watch_once(self.paths, recovered + 180)
                line = mac_idle.view_alert_line(recovered + 180, user_zone()) or ""
                self.assertIn("3 min", line)
                send.assert_called_once()
                self.assertIn(line, cast(str, send.call_args_list[0].args[0]))
            eligibility.mirror_busy_path("fixture/hana").unlink(missing_ok=True)
            (self.paths.mac_state / "claims/research.json").unlink(missing_ok=True)
            (self.paths.mac_state / "block.json").unlink(missing_ok=True)

    def test_a_remaining_idle_claim_counts_from_its_own_work(self) -> None:
        _ = self.claim()
        for reservation in ("block", "newer claim"):
            with self.subTest(reservation=reservation), mock.patch.object(mac_idle, "notify_outage", return_value=True) as send:
                self.forget_outage()
                mac_idle.write_record(self.paths.state / "idle.json", {"since": 1120})
                if reservation == "block":
                    self.block(start=1120)
                    path = self.paths.mac_state / "block.json"
                else:
                    path = self.claim(name="other", since=1100, work_idle_since=1120)
                mac_idle.watch_once(self.paths, 1120)
                path.unlink()
                mac_idle.watch_once(self.paths, 1180)
                send.assert_called_once()
                self.assertIn("MAC IDLE 3 min", mac_idle.view_alert_line(1180, user_zone()) or "")

    def test_recovery_keeps_the_block_notice_when_the_idle_message_has_not_been_sent(self) -> None:
        machine = self.machine_notices()
        self.block()
        sent_at = int(self.push_at())
        self.step(updated=datetime.fromtimestamp(sent_at, timezone.utc).isoformat())
        self.watch(sent_at)
        machine.assert_called_once()
        self.unreachable()
        self.watch(sent_at + 60)
        (self.paths.mac_state / "unreachable_until").unlink()
        self.watch(sent_at + 120)
        self.watch(self.push_at(sent_at + 120))
        machine.assert_called_once()

    def test_a_lost_connection_beside_a_github_job_does_not_end_the_idle_outage(self) -> None:
        _, idle, sent_at = self.sent_outage()
        start = mac_idle.read_record(self.paths.state / "alert.json")["since"]
        backoff = self.paths.mac_state / "unreachable_until"
        now = sent_at
        for lost in ("10000000", "invalid"):
            _ = backoff.write_text(lost)
            now += 60
            self.watch(now)
            self.assertIn(mac_idle.read_record(self.paths.state / "alert.json")["state"], ("unreachable", "unreadable"))
            backoff.unlink()
            with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
                now += 60
                self.watch(now)
        for now in range(now + 60, now + 600, 60):
            self.watch(now)
        idle.assert_called_once()
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], start)

    def test_a_github_job_keeps_the_sent_idle_block_message(self) -> None:
        machine = self.machine_notices()
        self.block()
        self.watch(1180)
        sent_at = int(self.push_at(1000))
        self.watch(sent_at)
        machine.assert_called_once()
        # A failed probe hides the block, so the watch reads the GitHub job.
        probe = self.paths.mac_state / "failed_probe"
        _ = probe.write_text("10000000\n")
        self.watch(sent_at + 60)
        with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
            for now in range(sent_at + 120, sent_at + 900, 60):
                self.watch(now)
        probe.unlink()
        for now in range(sent_at + 900, sent_at + 2400, 60):
            self.watch(now)
        machine.assert_called_once()
        # A later block has its own message.
        renewed = sent_at + 2400
        self.block(start=renewed)
        self.watch(int(self.push_at(renewed)))
        self.assertEqual(machine.call_count, 2)

    def test_the_time_of_a_github_job_does_not_count_for_the_idle_block_message(self) -> None:
        machine, _, sent_at = self.sent_outage()
        machine.reset_mock()
        self.block(start=sent_at + 60, behind_github_job=True)
        job_end = sent_at + 1500
        for now in range(sent_at + 60, job_end + 1, 60):
            self.watch(now)
        self.block(start=sent_at + 60)
        self.watch(job_end + 60)
        self.watch(int(self.push_at(job_end)) - 1)
        machine.assert_not_called()
        self.watch(int(self.push_at(job_end)))
        self.watch(int(self.push_at(job_end)) + 60)
        machine.assert_called_once()
        self.assertIn("for 10 min", cast(str, machine.call_args.args[1]))

    def test_a_bad_outage_field_makes_the_saved_reading_unreadable(self) -> None:
        self.watch(1180)
        path = self.paths.state / "alert.json"
        good = mac_idle.read_record(path)
        mac_idle.write_record(path, {**good, "silent_at": 1100, "continuing_outage": good})
        self.assertIsInstance(mac_idle_alert.read_alert(path), dict)
        for field, value, reason in (
                ("all_waiting", -1, "invalid all_waiting"), ("silent_at", "soon", "invalid silent_at"),
                ("idle_recovered_at", -1, "invalid idle_recovered_at"),
                ("continuing_outage", 1, "invalid continuing_outage: saved reading is not an object"),
                ("continuing_outage", {**good, "since": -1}, "invalid continuing_outage: invalid since")):
            with self.subTest(field=field, value=value):
                mac_idle.write_record(path, {**good, field: value})
                self.assertEqual(mac_idle_alert.read_alert(path), mac_idle_alert.UnreadableAlert(reason))

    def test_a_github_job_does_not_restart_the_wait_for_the_first_message(self) -> None:
        machine = self.machine_notices()
        self.watch(1180)
        with mock.patch.object(mac_test, "ci_activity", return_value=mac_test.CI_MAC_JOB_RUNNING):
            self.watch(1240)
        due = int(self.push_at(1180))
        self.watch(due - 1)
        machine.assert_not_called()
        self.watch(due)
        machine.assert_called_once()

    def test_a_queue_step_on_the_mac_ends_the_idle_outage(self) -> None:
        machine, idle, sent_at = self.sent_outage()
        claim = self.claim(working=True)
        self.watch(sent_at + 60)
        claim.unlink()
        self.check_new_outage(machine, idle, sent_at + 120)

    def test_the_idle_outage_ends_when_no_step_waits(self) -> None:
        machine, idle, sent_at = self.sent_outage()
        step_record.record_path(self.call.call_id).unlink()
        self.watch(sent_at + 60)
        self.step()
        self.check_new_outage(machine, idle, sent_at + 120)

    def check_outage_ends_beside_a_lost_connection(self) -> None:
        """The last step leaves while the Mac does not answer. The next idle outage sends one new message."""
        with self.outage_sender() as (fixture, _push, _run):
            mac_idle.watch_once(self.paths, 1600)
            self.assertEqual(fixture.count(), 1)
            step_record.record_path(self.call.call_id).unlink()
            self.unreachable()
            mac_idle.watch_once(self.paths, 1660)
            (self.paths.mac_state / "unreachable_until").unlink()
            self.step()
            for now in range(1720, 2400, 60):
                mac_idle.watch_once(self.paths, now)
            self.assertEqual(fixture.count(), 2)

    def test_the_outage_of_a_free_mac_ends_beside_a_lost_connection(self) -> None:
        self.check_outage_ends_beside_a_lost_connection()

    def test_the_outage_of_an_idle_claim_ends_beside_a_lost_connection(self) -> None:
        _ = self.claim()
        self.check_outage_ends_beside_a_lost_connection()

    def test_the_idle_outage_ends_when_the_mac_is_off(self) -> None:
        machine, idle, sent_at = self.sent_outage()
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
        self.watch(sent_at + 120)
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
        self.watch(sent_at + 180)
        self.assertEqual((machine.call_count, idle.call_count), (1, 1))
        self.check_new_outage(machine, idle, sent_at + 180)

    def test_mac_switched_off_sends_no_message_and_a_switched_on_mac_pushes(self) -> None:
        push_at = self.push_at()
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
        self.begin_outage()
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
             mock.patch.object(subprocess, "run",
                               return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            for now in (1180, push_at, push_at + 60):
                self.watch(now)
            run.assert_not_called()
            # The machine switch is the one switch: enabled.mac=off sends no message (List 2531).
            notify.assert_not_called()
            saved = mac_idle.read_record(self.paths.state / "alert.json")
            self.assertEqual((saved["state"], self.pushed()), ("unreachable", False))
            line = mac_idle_alert.alert_line(self.paths.state / "alert.json", push_at + 60, ZoneInfo("UTC"))
            self.assertIn("MAC UNREACHABLE", line or "")
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
            self.watch(push_at + 120)
            run.assert_called_once()
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--text-id") + 1], "mac_idle.unreachable")
            self.assertTrue(self.pushed())

    def test_a_blocked_mac_that_does_not_answer_still_pushes(self) -> None:
        # A block stops work, not messages: with the switch on, an outage is an error (List 2531).
        self.block()
        self.begin_outage()
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
             mock.patch.object(subprocess, "run",
                               return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            for now in (1180, self.push_at()):
                self.watch(now)
            notify.assert_called_once()
            run.assert_called_once()
        self.assertTrue(self.pushed())

    def test_a_push_ended_by_turning_the_mac_off_goes_again_when_the_mac_is_in_use(self) -> None:
        self.begin_outage()
        push_at = self.push_at()

        def pushed() -> bool:
            return bool(self.pushed())

        with (mock.patch.object(mac_idle, "notify_outage", return_value=True),
              mock.patch.object(subprocess, "run",
                                return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run):
            self.watch(push_at)
            run.assert_called_once()
            self.assertTrue(pushed())
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
            self.watch(push_at + 60)
            run.assert_called_once()
            self.assertFalse(pushed())
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
            self.watch(push_at + 120)
            self.assertEqual(run.call_count, 2)
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--key") + 1], "mac-idle-1000")
            self.assertTrue(pushed())

    def test_a_push_retired_while_no_step_waits_on_a_mac_off_goes_again_in_use(self) -> None:
        self.begin_outage()
        push_at = self.push_at()
        with (mock.patch.object(mac_idle, "notify_outage", return_value=True),
              mock.patch.object(subprocess, "run",
                                return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run):
            self.watch(push_at)
            run.assert_called_once()
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
            for record in (self.root / "steps").glob("*.json"):
                record.unlink()
            (self.paths.mac_state / "unreachable_until").unlink()
            self.watch(push_at + 60)
            saved = mac_idle.read_record(self.paths.state / "alert.json")
            self.assertEqual((saved["since"], self.pushed()), (1000, False))
            with mock.patch.object(time, "time", return_value=push_at + 60):
                self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 0)
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
            self.step()
            next_outage = push_at + 120
            self.begin_outage(next_outage)
            self.watch(self.push_at(next_outage) - 1)
            run.assert_called_once()
            self.watch(self.push_at(next_outage))
            self.assertEqual(run.call_count, 2)
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--text-id") + 1], "mac_idle.unreachable")
            self.assertEqual(command[command.index("--key") + 1], f"mac-idle-{next_outage:g}")

    def test_one_push_goes_across_no_waiting_steps_and_a_free_mac_reading_starts_a_new_outage(self) -> None:
        """A free Mac with waiting steps is a message outage, so a later unreachable reading pushes again."""
        def saved() -> tuple[str, str, int, bool]:
            alert = mac_idle.read_record(self.paths.state / "alert.json")
            return (str(alert["state"]), str(alert["cause"]), cast(int, alert["waiting"]), self.pushed())

        self.begin_outage()
        push_at = self.push_at()
        with (mock.patch.object(mac_idle, "notify_build_queue", return_value=True),
              mock.patch.object(mac_idle, "push_outage", return_value=True) as push):
            self.watch(push_at)
            self.assertEqual(saved(), ("unreachable", "", 1, True))
            for record in (self.root / "steps").glob("*.json"):
                record.unlink()
            self.watch(push_at + 60)
            self.assertEqual(saved(), ("unreachable", "", 0, True))
            self.step()
            (self.paths.mac_state / "unreachable_until").unlink()
            push.assert_called_once()
            self.watch(push_at + 120)
            self.assertEqual(saved(), ("idle", "free", 1, False))
            next_outage = push_at + 180
            self.begin_outage(next_outage)
            self.watch(self.push_at(next_outage) - 1)
            self.assertEqual(saved(), ("unreachable", "", 1, False))
            self.watch(self.push_at(next_outage))
            self.assertEqual(saved(), ("unreachable", "", 1, True))
        self.assertEqual(push.call_count, 2)

    def test_probe_backoff_renewal_sends_one_push_for_the_same_outage(self) -> None:
        push_at = self.push_at()
        backoff = self.paths.mac_state / "unreachable_until"
        _ = (self.paths.mac_state / "failed_probe").write_text(str(push_at + 90))
        _ = backoff.write_text(str(push_at + 30))
        mac_idle.watch_once(self.paths, 1000)

        with (mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as repair,
              mock.patch.object(mac_idle, "push_outage", return_value=True) as push):
            self.watch(push_at)
            push.assert_called_once()
            self.watch(push_at + 60)
            _ = backoff.write_text(str(push_at + 150))
            self.watch(push_at + 120)

        push.assert_called_once()
        repair.assert_not_called()
        self.assertTrue(self.pushed())

    def test_parked_app_claim_alert_names_holder_and_never_repairs(self) -> None:
        self.waiting_steps(7)
        _ = self.claim()
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
             mock.patch.object(mac_idle, "unit_labels_for", return_value={}) as labels, \
             mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            mac_idle.watch_once(self.paths, 1180)
            mac_idle.watch_once(self.paths, 1600)
            labels.assert_called_once_with(["research"], os.environ)
            notify.assert_called_once()
            run.assert_not_called()
        line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1600, ZoneInfo("UTC"))
        self.assertIn("Claim of research (P15 F11 L0 run)", line or "")
        self.assertEqual(self.rows(), [])

    def test_free_idle_messages_builds_once_without_a_phone_push(self) -> None:
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
             mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
            mac_idle.watch_once(self.paths, 1600)
            mac_idle.watch_once(self.paths, 1660)
        notify.assert_called_once()
        run.assert_not_called()
        self.assertEqual(len(self.rows()), 1)

    def test_push_failures_retry_same_key_until_accepted(self) -> None:
        for code in (4, 3, 2):
            with self.subTest(code=code), mock.patch.object(subprocess, "run", side_effect=[
                subprocess.CompletedProcess[str]([], code, "not delivered", ""),
                subprocess.CompletedProcess[str]([], 0, "SENT", "")]) as run, redirect_stderr(io.StringIO()) as errors:
                self.forget_outage()
                self.begin_outage(1000 + code)
                self.watch(1700)
                self.assertIs(self.pushed(), False)
                self.watch(1760)
                self.watch(1820)
                self.assertEqual(run.call_count, 2)
                commands = [cast(list[str], call.args[0]) for call in run.call_args_list]
                self.assertEqual([command[command.index("--key") + 1] for command in commands],
                                 [f"mac-idle-{1000 + code}"] * 2)
                self.assertEqual(len(errors.getvalue().splitlines()), 1)

    def test_duty_resolution_and_send_failures_retry_without_duplicate_success(self) -> None:
        self.block()
        recipient = duty_alert.Recipient(BUILD_QUEUE_HOLDER.id)
        answers = [subprocess.CompletedProcess[str]([], 3, "FAILED", ""),
                   subprocess.CompletedProcess[str]([], 1, "QUEUED", "")]
        with mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
             mock.patch.object(duty_alert, "recipient", side_effect=[OSError("fixture staff unavailable"), recipient, recipient]), \
             mock.patch.object(subprocess, "run", side_effect=answers) as run, redirect_stderr(io.StringIO()) as errors:
            for now in (1180, 1240, 1300, 1360):
                mac_idle.watch_once(self.paths, now)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(len(errors.getvalue().splitlines()), 2)
        self.assertEqual(self.sent_keys(run), ["mac-idle-showrunner-1000-1000"] * 2)

    def test_disk_exclusion_alerts_without_retrying_the_excluded_call(self) -> None:
        for state in (step_record.StepState.WAITING_HOLD, step_record.StepState.WAITING_MAC,
                      step_record.StepState.ON_NATEDEV):
            with self.subTest(state=state):
                step_record.write(step_record.StepRecord(
                    self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), "test",
                    step_record.NamedPackage(self.call.package), step_record.NatedevOnly("disk"), state, "1970-01-01T00:16:40Z"))
                (self.paths.state / "alert.json").unlink(missing_ok=True)
                with mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
                     mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as notify, \
                     mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
                    mac_idle.watch_once(self.paths, 1600)
                saved = mac_idle.read_record(self.paths.state / "alert.json")
                self.assertEqual((saved["waiting"], saved["cause"]), (1, "disk"))
                self.assertIn("disk", mac_idle_alert.alert_line(
                    self.paths.state / "alert.json", 1600, ZoneInfo("UTC")) or "")
                notify.assert_called_once()
                message = cast(str, notify.call_args.args[0])
                self.assertIn("disk", message)
                push.assert_not_called()
                self.assertEqual(self.rows(), [])

    def test_eligibility_disk_exclusion_survives_local_compilation_and_alerts(self) -> None:
        environment = dict(os.environ)
        fixture = VerifyMacMemoryRetryFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.environment["VERIFY_PROC_ROOT"] = "/proc"
        configuration = Path(fixture.environment["CONF_DIR"])
        _ = write_config_fixture(configuration / "build_folders.conf",
            "patterns.tool={purpose}{suffix}\npatterns.legacy-stable={purpose}\n")
        _ = write_config_fixture(fixture.root / "build_admission.conf", "running_pass_seconds=5\n")
        _ = fixture.hold_memory()
        fixture.write_executable(fixture.bin_directory / "ssh",
                                 "#!/bin/sh\nprintf 'free_gib=0\\nhost=test-mac\\nrc=0\\n'\n")
        process = fixture.start_verify("test", "sample", "--no-cache", extra={
            "TEST_RUNNER_BUSY_UNTIL": str(fixture.runner_state / "mac-free"),
            "TEST_RUNNER_BUSY_REASON": "disk"})
        self.addCleanup(fixture.stop_verify, process)
        fixture.wait_for_memory_wait(process)
        def recorded_disk_exclusion() -> bool:
            for path in (fixture.root / "verify-steps").glob("*.json"):
                row = cast(dict[str, object], json.loads(path.read_text()))
                if row.get("mac_disk_exclusions") == ["mac"]:
                    return True
            return False

        fixture.wait_until(recorded_disk_exclusion, "the recorded Mac disk exclusion", (process,))
        records = list((fixture.root / "verify-steps").glob("*.json"))
        self.assertEqual(len(records), 1)
        with mock.patch.dict(os.environ, {
            "VERIFY_STEPS_DIR": str(records[0].parent), "VERIFY_PROC_ROOT": "/proc"}):
            record = step_record.read(records[0].stem)
        if not isinstance(record, step_record.StepRecord):
            self.fail(f"Expected a live step record, got {record!r}")
        self.assertEqual(record.mac_disk_exclusions, ("mac",))
        self.assertIsInstance(record.runs_on, step_record.AnyTarget)
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        step_record.record_path(self.call.call_id).unlink()
        destination = step_record.record_path(record.call_id)
        _ = destination.write_bytes(records[0].read_bytes())
        self.process(record.pid, 1, record.proc_start, ("bash", "verify.sh", "test", "sample"))
        observed_at = datetime.fromisoformat(record.updated).timestamp() + 600
        for state in ("waiting_hold", "waiting_mac", "on_natedev", "writes_tree on_natedev"):
            with self.subTest(state=state):
                _ = step_record.state_path(record.call_id).write_text(state + "\n")
                decoded = step_record.read(record.call_id)
                if not isinstance(decoded, step_record.StepRecord):
                    self.fail(f"Expected a live step record, got {decoded!r}")
                self.assertEqual(decoded.mac_disk_exclusions, ("mac",))
                (self.paths.state / "alert.json").unlink(missing_ok=True)
                with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as notify, \
                     mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
                     mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
                    mac_idle.watch_once(self.paths, observed_at)
                saved = mac_idle.read_record(self.paths.state / "alert.json")
                if state == "writes_tree on_natedev":
                    self.assertEqual((saved["waiting"], saved["cause"]), (0, "free"))
                    self.assertIsNone(mac_idle_alert.alert_line(
                        self.paths.state / "alert.json", observed_at, ZoneInfo("UTC")))
                    notify.assert_not_called()
                    push.assert_not_called()
                else:
                    self.assertEqual((saved["waiting"], saved["cause"]), (1, "disk"))
                    self.assertIn("disk", mac_idle_alert.alert_line(
                        self.paths.state / "alert.json", observed_at, ZoneInfo("UTC")) or "")
                    notify.assert_called_once()
                    push.assert_not_called()

    def test_a_disk_excluded_step_names_disk_only_when_no_other_step_waits_for_the_mac(self) -> None:
        self.process(125, 1, "458", ("bash", "/repo/scripts/direct/verify.sh", "test", "other"))
        step_record.write(step_record.StepRecord(
            "disk-call", 125, "458", Path(self.call.repo), "test", step_record.NamedPackage("other"),
            step_record.AnyTarget(("mac", "natedev"), ("mac",)), step_record.StepState.WAITING_HOLD,
            "1970-01-01T00:16:40Z", mac_disk_exclusions=("mac",)))
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            mac_idle.watch_once(self.paths, 1600)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["waiting"], saved["cause"]), (2, "free"))
        self.assertIn("Mac disk exclusion", cast(str, saved["detail"]))
        step_record.record_path(self.call.call_id).unlink()
        (self.paths.state / "alert.json").unlink()
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            mac_idle.watch_once(self.paths, 1601)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual((saved["waiting"], saved["cause"]), (1, "disk"))

    def test_disk_evidence_does_not_make_natedev_only_steps_wait_for_the_mac(self) -> None:
        for kind, reason in (("lint", "step writes the tree"), ("test", "local files"),
                             ("build", "creates a Linux install"), ("final", "full gate runs on natedev")):
            with self.subTest(kind=kind, reason=reason):
                step_record.write(step_record.StepRecord(
                    self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), kind,
                    step_record.NamedPackage(self.call.package), step_record.NatedevOnly(reason),
                    step_record.StepState.ON_NATEDEV, "1970-01-01T00:16:40Z", mac_disk_exclusions=("mac",)))
                (self.paths.state / "alert.json").unlink(missing_ok=True)
                with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as notify, \
                     mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
                    mac_idle.watch_once(self.paths, 1600)
                self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["waiting"], 0)
                notify.assert_not_called()
                push.assert_not_called()

    def test_disk_alert_clears_when_the_floor_sweep_allows_the_step(self) -> None:
        step_record.write(step_record.StepRecord(
            self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), "test",
            step_record.NamedPackage(self.call.package), step_record.NatedevOnly("disk"), step_record.StepState.ON_NATEDEV,
            "1970-01-01T00:16:40Z"))
        with mock.patch.object(mac_idle, "push_outage", return_value=True) as push:
            mac_idle.watch_once(self.paths, 1600)
        push.assert_not_called()
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["cause"], "disk")
        config = eligibility.read_config(self.root / "mac_test.conf")
        with (mock.patch.object(offload.ProcessController, "capture", return_value=offload.CommandOutput(0, "", "")),
              mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(config.free_floor_gib, "fake-mac"))):
            answer = offload.ensure_mac_disk_floor(offload.ProcessController(), config,
                eligibility.KnownRepository("hana"), offload.ProbeSnapshot(0, "fake-mac"))
        self.assertEqual(answer, offload.MacDiskReady(config.free_floor_gib))
        self.step(state=step_record.StepState.ON_MAC)
        mac_idle.watch_once(self.paths, 1601)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual(saved["waiting"], 0)
        self.assertNotEqual(saved["cause"], "disk")
        self.assertIsNone(mac_idle_alert.alert_line(
            self.paths.state / "alert.json", 1601, ZoneInfo("UTC")))

    def test_admission_query_failure_reports_reason_and_preserves_independent_checks(self) -> None:
        for blocked, reason in ((False, "no socket"), (True, "connect refused")):
            with self.subTest(blocked=blocked, reason=reason):
                if blocked:
                    self.block()
                (self.paths.state / "alert.json").unlink(missing_ok=True)
                with mock.patch.object(admission_client, "view", side_effect=wire.AdmissionUnavailable(reason)), \
                     mock.patch.object(mac_idle, "notify_outage", side_effect=REAL_NOTIFY_OUTAGE), \
                     mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as notify, \
                     redirect_stderr(io.StringIO()) as errors:
                    mac_idle.watch_once(self.paths, 1180)
                    mac_idle.watch_once(self.paths, 1240)
                line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1240, ZoneInfo("UTC")) or ""
                self.assertIn("admission query failed", line)
                self.assertIn(reason, line)
                self.assertIn(reason, errors.getvalue())
                message = cast(str, notify.call_args_list[0].args[0])
                self.assertIn(reason, message)
                mac_idle.watch_once(self.paths, 1300)
                self.assertNotIn("admission query failed", mac_idle_alert.alert_line(
                    self.paths.state / "alert.json", 1300, ZoneInfo("UTC")) or "")

    def test_admission_numeric_overflow_reports_query_failure_without_stopping_the_watcher(self) -> None:
        reply = wire.encode_reply(wire.BuildHistoryReply(10**400))
        with mock.patch.object(self.admission.server, "line_filter", return_value=reply), \
             mock.patch.object(mac_idle, "notify_build_queue", return_value=True), \
             redirect_stderr(io.StringIO()) as errors:
            mac_idle.watch_once(self.paths, 1180)
            mac_idle.watch_once(self.paths, 1240)
        line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1240, ZoneInfo("UTC")) or ""
        self.assertIn("admission query failed: invalid admission message", line)
        self.assertIn("admission query failed: invalid admission message", errors.getvalue())
        mac_idle.watch_once(self.paths, 1300)
        self.assertNotIn("admission query failed", mac_idle_alert.alert_line(
            self.paths.state / "alert.json", 1300, ZoneInfo("UTC")) or "")

    def test_unreachable_notifies_and_pushes_but_unreadable_only_saves_diagnostics(self) -> None:
        push_at = self.push_at()
        unreachable_until = str(push_at + 120)
        for name, content, state, total, tests in (
                ("unreachable_until", unreachable_until, "unreachable", 1, "1 test waits"),
                ("unreachable_until", unreachable_until, "unreachable", 3, "3 tests wait"),
                ("block.json", "{", "unreadable", 1, ""), ("claims/bad.json", "{", "unreadable", 1, "")):
            self.waiting_steps(total)
            path = self.paths.mac_state / name
            path.parent.mkdir(exist_ok=True)
            _ = path.write_text(content)
            self.forget_outage()
            mac_idle.watch_once(self.paths, 1000)
            with self.subTest(name=name, waiting=total), mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify, \
                 mock.patch.object(mac_idle, "notify_build_queue") as repair, \
                 mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "SENT", "")) as run:
                self.watch(1179)
                notify.assert_not_called()
                run.assert_not_called()
                self.watch(1180)
                saved = mac_idle.read_record(self.paths.state / "alert.json")
                self.assertEqual(saved["state"], state)
                self.assertTrue(mac_idle_alert.alert_line(self.paths.state / "alert.json", 1180, ZoneInfo("UTC")))
                if state == "unreachable":
                    notify.assert_called_once()
                else:
                    notify.assert_not_called()
                run.assert_not_called()
                self.watch(push_at - 1)
                run.assert_not_called()
                self.watch(push_at)
                if state == "unreachable":
                    run.assert_called_once()
                self.watch(push_at + 60)
                if state == "unreachable":
                    notify.assert_called_once()
                    run.assert_called_once()
                    command = cast(list[str], run.call_args.args[0])
                    for flag, value in (("--text-id", "mac_idle.unreachable"), ("--need", "blocked"),
                                        ("--key", "mac-idle-1000"), ("--recipient-key", "user")):
                        self.assertEqual(command[command.index(flag) + 1], value)
                    self.assertIn("--repeat-minutes", command)
                    self.assertEqual(command[command.index("--clears-when") + 1],
                        f"{mac_idle.SCRIPTS}/lib/py {mac_idle.SCRIPTS}/buildlog/mac_idle.py cleared --since 1000")
                    self.assertIn(f"minutes={int((push_at - 1000) // 60)}", command)
                    self.assertIn(f"tests={tests}", command)
                else:
                    notify.assert_not_called()
                    run.assert_not_called()
                repair.assert_not_called()
                self.assertEqual(self.rows(), [])
            path.unlink()
            for record in step_record.record_directory().glob("waiting-*.json"):
                record.unlink()

    def test_dead_remote_holder_does_not_hide_the_idle_alert(self) -> None:
        self.waiting_steps(1)
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                claim = self.claim(working=True)
                row = mac_idle.read_record(claim)
                row["proc_start"] = "ended-owner"
                if legacy:
                    claim.unlink()
                    claim = self.paths.mac_state / "run.json"
                mac_idle.write_record(claim, row)
                before = claim.read_bytes()
                self.assertIsInstance(mac_idle.mac_work(self.paths, 1600), mac_idle.FreeMac)
                with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
                    mac_idle.watch_once(self.paths, 1600)
                saved = mac_idle.read_record(self.paths.state / "alert.json")
                self.assertEqual((saved["state"], saved["cause"], saved["waiting"]), ("idle", "free", 1))
                self.assertEqual(saved["kept_claims"], 1)
                line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1600, ZoneInfo("UTC")) or ""
                self.assertIn("1 step waits for the Mac", line)
                self.assertIn("1 claim kept for cleanup", line)
                self.assertIn("Kept claims hold no work", line)
                self.assertNotIn("no claim", line)
                self.assertEqual(claim.read_bytes(), before)
                claim.unlink()

    def test_idle_reading_counts_all_kept_claims(self) -> None:
        self.waiting_steps(2)
        before: dict[Path, bytes] = {}
        for name in ("first", "second"):
            path = self.claim(working=True, name=name)
            row = mac_idle.read_record(path)
            row["proc_start"] = "ended-owner"
            mac_idle.write_record(path, row)
            before[path] = path.read_bytes()
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            mac_idle.watch_once(self.paths, 1600)
        saved = mac_idle.read_record(self.paths.state / "alert.json")
        self.assertEqual(saved["kept_claims"], 2)
        line = mac_idle_alert.alert_line(self.paths.state / "alert.json", 1600, ZoneInfo("UTC")) or ""
        self.assertIn("2 steps wait for the Mac", line)
        self.assertIn("2 claims kept for cleanup", line)
        self.assertIn("Kept claims hold no work", line)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_kept_claim_counts_fresh_mac_work_after_its_holder_ends(self) -> None:
        claim = self.claim(working=True)
        row = mac_idle.read_record(claim)
        row.update(proc_start="ended-owner", cleanup_pending=True)
        mac_idle.write_record(claim, row)
        paths = mac_test.StatePaths(self.paths.mac_state)
        config = mac_test.read_config()
        zone = ZoneInfo("UTC")

        def sample(activity: mac_test.MacActivity, now: float) -> None:
            with (mock.patch.object(mac_test, "check_mac_activity", return_value=activity),
                  mock.patch.object(mac_test, "utc_now", return_value=datetime.fromtimestamp(now, timezone.utc))):
                self.assertTrue(mac_test.claim_watch_pass(paths, config))

        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            sample(mac_test.MacIdle(), 1600)
            mac_idle.watch_once(self.paths, 1600)
            self.assertIn("1 claim kept for cleanup", mac_idle.view_alert_line(1600, zone) or "")

            sample(mac_test.MacActive(1, 1), 1660)
            self.assertIsNone(mac_idle.view_alert_line(1660, zone))
            mac_idle.watch_once(self.paths, 1660)
            saved = mac_idle.read_record(self.paths.state / "alert.json")
            self.assertEqual((saved["state"], saved["since"]), ("busy", 0))

            sample(mac_test.ActivityCheckFailed("no reply"), 1720)
            self.assertIsInstance(mac_idle.mac_work(self.paths, 1720), mac_idle.LocalWorkOnMac)
            self.assertEqual(mac_idle.mac_work(self.paths, 1961), mac_idle.FreeMac(1))
            sample(mac_test.MacActive(1, 1), 2020)
            self.assertIsInstance(mac_idle.mac_work(self.paths, 2020), mac_idle.LocalWorkOnMac)
            sample(mac_test.MacActive(1, 0), 2080)
            self.assertEqual(mac_idle.mac_work(self.paths, 2080), mac_idle.FreeMac(1))

    def test_newer_probe_failure_takes_precedence_over_saved_mac_work(self) -> None:
        claim = self.claim(working=True)
        row = mac_idle.read_record(claim)
        observed = 1660
        paths = mac_test.StatePaths(self.paths.mac_state)
        config = mac_test.read_config()
        probe = self.paths.mac_state / "failed_probe"
        backoff = self.paths.mac_state / "unreachable_until"
        for holder in (row, {**row, "proc_start": "ended-owner", "cleanup_pending": True}):
            mac_idle.write_record(claim, holder)
            with (mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacActive(1, 1)),
                  mock.patch.object(mac_test, "utc_now", return_value=datetime.fromtimestamp(observed, timezone.utc))):
                self.assertTrue(mac_test.claim_watch_pass(paths, config))
            for marker in (probe, backoff):
                with self.subTest(marker=marker.name, owner=holder["proc_start"]):
                    _ = marker.write_text("1800")
                    os.utime(marker, (observed - 1, observed - 1))
                    self.assertIsInstance(mac_idle.mac_work(self.paths, 1720), mac_idle.LocalWorkOnMac)
                    os.utime(marker, (observed + 1, observed + 1))
                    self.assertEqual(mac_idle.mac_work(self.paths, 1720), mac_idle.MacUnreachable(1800))
                marker.unlink()

    def test_failure_after_the_work_probe_takes_precedence_over_its_sample(self) -> None:
        claim = self.claim(working=True)
        row = mac_idle.read_record(claim)
        row.update(proc_start="ended-owner", cleanup_pending=True)
        mac_idle.write_record(claim, row)
        now = 1660

        def check(config: mac_test.MacTestConfig, host: str) -> mac_test.MacActivity:
            nonlocal now
            self.assertEqual(host, config.host)
            now += 2
            marker = self.paths.mac_state / "failed_probe"
            _ = marker.write_text("1800\n")
            os.utime(marker, (now - 1, now - 1))
            return mac_test.MacActive(1, 1)

        with (mock.patch.object(mac_test, "check_mac_activity", side_effect=check),
              mock.patch.object(mac_test, "utc_now", side_effect=lambda: datetime.fromtimestamp(now, timezone.utc))):
            self.assertTrue(mac_test.claim_watch_pass(mac_test.StatePaths(self.paths.mac_state), mac_test.read_config()))
        self.assertEqual(mac_idle.mac_work(self.paths, now), mac_idle.MacUnreachable(1800))

    def test_work_on_a_previous_host_keeps_idle_and_outage_alerts(self) -> None:
        claim = self.claim(working=True)
        row = mac_idle.read_record(claim)
        row["remote_host"] = "previous-mac"
        mac_idle.write_record(claim, {**row, "proc_start": "ended-owner", "cleanup_pending": True})
        marker = self.paths.mac_state / "failed_probe"
        _ = marker.write_text("1800\n")
        os.utime(marker, (1659, 1659))

        with (mock.patch.object(mac_test, "check_mac_activity", return_value=mac_test.MacActive(1, 1)) as check,
              mock.patch.object(mac_test, "utc_now", return_value=datetime.fromtimestamp(1660, timezone.utc))):
            config = mac_test.read_config()
            self.assertTrue(mac_test.claim_watch_pass(mac_test.StatePaths(self.paths.mac_state), config))
            check.assert_called_once_with(config, "previous-mac")
        self.assertEqual(mac_idle.mac_work(self.paths, 1720), mac_idle.MacUnreachable(1800))

        marker.unlink()
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            mac_idle.watch_once(self.paths, 1720)
        self.assertIn("1 claim kept for cleanup", mac_idle.view_alert_line(1720, ZoneInfo("UTC")) or "")

        mac_idle.write_record(claim, row)
        self.assertEqual(mac_idle.mac_work(self.paths, 1720), mac_idle.FreeMac())

    def test_dead_process_claim_is_free_and_live_remote_holder_is_busy(self) -> None:
        _ = self.claim(working=True, remote=False)
        self.assertIsInstance(mac_idle.mac_work(self.paths, 1180), mac_idle.FreeMac)
        _ = self.claim(working=True)
        self.assertIsInstance(mac_idle.mac_work(self.paths, 1180), mac_idle.LocalWorkOnMac)

    def test_cleared_reads_only_fresh_saved_result(self) -> None:
        self.unreachable()
        with mock.patch.object(time, "time", return_value=1180):
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 1)
            mac_idle.watch_once(self.paths, 1000)
            mac_idle.watch_once(self.paths, 1180)
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 1)
            self.assertEqual(mac_idle.main(["cleared", "--since", "999"]), 0)
            step_record.record_path(self.call.call_id).unlink(missing_ok=True)
            mac_idle.watch_once(self.paths, 1180)
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 0)
        with mock.patch.object(time, "time", return_value=1481):
            self.assertEqual(mac_idle.main(["cleared", "--since", "999"]), 1)

    def test_cleared_stops_a_sent_push_when_the_user_turns_the_mac_off(self) -> None:
        self.begin_outage()
        with mock.patch.object(time, "time", return_value=1180):
            mac_idle.watch_once(self.paths, 1180)
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 1)
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 0)
            _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=on\n")
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 1)
            # A block stops work, not messages: the push stays (List 2531).
            self.block()
            self.assertEqual(mac_idle.main(["cleared", "--since", "1000"]), 1)


    def test_alert_boundary_validates_fields_and_line_is_fast_without_subprocess(self) -> None:
        self.block("research\u001b\n", "run\u0000")
        mac_idle.watch_once(self.paths, 1180)
        path = self.paths.state / "alert.json"
        saved = mac_idle.read_record(path)
        started = time.monotonic()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("file read only")):
            line = mac_idle_alert.alert_line(path, 1180, ZoneInfo("UTC"))
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertIn("MAC BLOCKED by research since 00:16 (run): ", line or "")
        self.assertNotIn("\u001b", line or "")
        invalid_values: tuple[tuple[str, object], ...] = (("version", True), ("written", float("nan")), ("since", "1000"),
                               ("changed", None), ("changed", True), ("changed", "1000"), ("changed", -1),
                               ("changed", float("nan")), ("changed", float("inf")), ("changed", 10 ** 400),
                               ("waiting", True), ("state", "other"), ("cause", "other"), ("holder", 1),
                               ("detail", []), ("until", -1), ("until", 10 ** 400), ("messaged", 1))
        for field, invalid in invalid_values:
            with self.subTest(field=field):
                mac_idle.write_record(path, {**saved, field: invalid})
                self.assertIsInstance(mac_idle_alert.read_alert(path), mac_idle_alert.UnreadableAlert)
        mac_idle.write_record(path, saved)
        self.assertIn("no reading since", mac_idle_alert.alert_line(path, 1481, ZoneInfo("UTC")) or "")

    def test_idle_eligible_wait_without_a_leave_hook_gets_one_row(self) -> None:
        with mock.patch.object(mac_idle, "notify_build_queue") as send:
            self.two_passes()
        send.assert_not_called()
        self.assertEqual([(row["cause"], row["action"], row["wait"]) for row in self.rows()],
                         [("missing_leave_hook", "recorded", "memory")])
        self.assertEqual(len(self.admission.server.waiters), 1)

    def test_waiting_check_doc_and_lint_records_get_repairs_without_argv_selection(self) -> None:
        self.admission.end_fixture_owner(124)
        self.process(123, 1, "456", ("bash", "unrelated-name"))
        for kind, state in (("check", step_record.StepState.WAITING_HOLD),
                            ("doc", step_record.StepState.WAITING_MAC),
                            ("lint", step_record.StepState.WAITING_MAC)):
            with self.subTest(kind=kind):
                self.step(kind, state)
                with mock.patch("subprocess.run", side_effect=AssertionError("no eligibility subprocess")), \
                     mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
                    self.two_passes()
                calls = mac_idle.waiting_calls(self.paths, mac_idle.processes(self.paths.proc))
                self.assertEqual([(call.kind, call.package, call.wait_state.value) for call in calls],
                                 [(kind, "", state.value)])
                self.assertEqual([(row["cause"], row["wait"], row["package"]) for row in self.rows()],
                                 [("idle_with_waiter", state.value, "")])
                mac_idle.call_path(self.paths, self.call.call_id).with_suffix(".cases").unlink()
                for path in (self.root / "buildlog").glob("*/*.jsonl"):
                    path.unlink()

    def test_natedev_only_and_running_records_do_not_trigger_repairs(self) -> None:
        for allowed, state in ((False, step_record.StepState.WAITING_HOLD),
                               (False, step_record.StepState.WAITING_MAC),
                               (True, step_record.StepState.ON_MAC),
                               (True, step_record.StepState.ON_NATEDEV)):
            with self.subTest(allowed=allowed, state=state):
                self.step("test", state, allowed)
                with mock.patch.object(mac_idle, "notify_build_queue") as send:
                    self.two_passes()
                send.assert_not_called()
                self.assertEqual(self.rows(), [])

    def test_linux_only_waits_and_linux_execution_never_trigger_mac_repairs(self) -> None:
        cases = (
            (step_record.AnyTarget(("aws",)), step_record.StepState.WAITING_HOLD, ""),
            (step_record.AnyTarget(("aws",)), step_record.StepState.WAITING_SSH, ""),
            (step_record.AnyTarget(("mac", "aws"), ("mac",)), step_record.StepState.ON_SSH, "aws"),
        )
        for permission, state, selected in cases:
            with self.subTest(state=state, selected=selected):
                step_record.write(step_record.StepRecord(
                    self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), "check",
                    step_record.WorkspacePackages(), permission, state, "1970-01-01T00:16:40Z",
                    selected_target=selected))
                self.assertIsInstance(step_record.read(self.call.call_id), step_record.StepRecord)
                with mock.patch.object(mac_idle, "notify_build_queue") as send:
                    self.two_passes()
                send.assert_not_called()
                self.assertEqual(mac_idle.waiting_calls(self.paths, mac_idle.processes(self.paths.proc)), ())
                self.assertEqual(self.rows(), [])

    def test_mixed_target_record_keeps_mac_wait_observation_after_decoding(self) -> None:
        step_record.write(step_record.StepRecord(
            self.call.call_id, self.call.pid, self.call.start, Path(self.call.repo), "test",
            step_record.NamedPackage("sample"), step_record.AnyTarget(("studio", "aws"), ("studio",)),
            step_record.StepState.WAITING_HOLD, "1970-01-01T00:16:40Z"))

        self.two_passes()

        calls = mac_idle.waiting_calls(self.paths, mac_idle.processes(self.paths.proc))
        self.assertEqual([(call.call_id, call.package) for call in calls], [(self.call.call_id, "sample")])
        self.assertEqual([row["cause"] for row in self.rows()], ["missing_leave_hook"])

    def test_unreadable_and_stale_records_are_named_without_hiding_a_live_waiter(self) -> None:
        step_record.write(step_record.StepRecord("stale-call", 123, "old-start", Path(self.call.repo),
            "check", step_record.WorkspacePackages(), step_record.AnyTarget(("mac", "natedev"), ("mac",)), step_record.StepState.WAITING_MAC, "2026-10-28T22:00:00Z"))
        damaged = step_record.record_path("damaged-call")
        _ = damaged.write_text("{")
        errors = io.StringIO()
        with redirect_stderr(errors), mock.patch.object(mac_idle, "notify_build_queue") as send:
            self.two_passes()
        send.assert_not_called()
        self.assertIn("ignored stale step record stale-call", errors.getvalue())
        self.assertIn("ignored unreadable step record damaged-call", errors.getvalue())
        self.assertEqual([row["call_id"] for row in self.rows()], [self.call.call_id])
        self.assertEqual(mac_idle.read_record(self.paths.state / "idle.json"), {"since": 1000})
        self.assertTrue(damaged.exists())

    def test_verify_argv_and_retry_registration_without_a_step_record_do_not_trigger_repairs(self) -> None:
        step_record.record_path(self.call.call_id).unlink(missing_ok=True)
        with mock.patch.object(mac_idle, "notify_build_queue") as send:
            self.two_passes()
        send.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_doc_record_with_a_hooked_waiter_sends_one_message(self) -> None:
        self.process(123, 1, "456", ("bash", "unrelated-name"))
        self.hooked_waiter()
        self.step("doc", step_record.StepState.WAITING_MAC)
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send:
            self.two_passes()
        send.assert_called_once()
        reported = cast(str, send.call_args.args[0])
        self.assertIn(f"Repo {self.call.repo}", reported)
        self.assertIn("verify.sh doc , pid 123", reported)
        self.assertEqual([(row["cause"], row["wait"]) for row in self.rows()],
                         [("idle_with_waiter", "memory")])

    def test_any_claim_stops_repairs(self) -> None:
        claims = self.paths.mac_state / "claims"
        claims.mkdir()
        claim = claims / "repo.json"
        _ = claim.write_text("claim must stay unchanged")
        self.two_passes()
        self.assertEqual(claim.read_text(), "claim must stay unchanged")
        self.assertEqual(self.rows(), [])

    def hooked_waiter(self) -> None:
        self.process(124, 123, "457", ("bash", "-c", "step"),
                     {"BUILDLOG_CALL_ID": self.call.call_id, "LINT_QUEUE_LEAVE_HOOK": "check Mac"})

    def test_unknown_cause_sends_once_for_the_call(self) -> None:
        call = self.call
        self.hooked_waiter()
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send:
            self.two_passes()
        send.assert_called_once_with(mac_idle.repair_message(
            replace(call, wait_state=step_record.StepState.WAITING_HOLD), "idle_with_waiter"))
        self.assertEqual([row["action"] for row in self.rows()], ["message_showrunner"])

    def test_failed_send_stays_one_case_until_it_is_accepted(self) -> None:
        self.hooked_waiter()
        with mock.patch.object(mac_idle, "notify_build_queue", side_effect=[False, True]) as send:
            self.two_passes()
            mac_idle.watch_once(self.paths, 1300)
        self.assertEqual(send.call_count, 2)
        self.assertEqual([row["action"] for row in self.rows()], ["message_pending"])

    def test_hold_wait_without_explicit_hook_records_a_missing_leave_hook(self) -> None:
        self.admission.end_fixture_owner(124)
        self.process(124, 123, "457", (sys.executable, "/scripts/build_targets.py", "wait-local",
            "--call-id", self.call.call_id), {"BUILDLOG_CALL_ID": self.call.call_id})
        self.two_passes()
        self.assertEqual([(row["cause"], row["action"], row["wait"]) for row in self.rows()],
                         [("missing_leave_hook", "recorded", "build_hold")])

    def test_pid_reuse_never_repairs_a_call_and_names_the_stale_record(self) -> None:
        self.process(123, 1, "999", ("bash", "/scripts/verify.sh", "test", "sample"))
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.two_passes()
        self.assertIn("ignored stale step record v-call", errors.getvalue())
        self.assertEqual(self.rows(), [])

    def test_routing_wait_requires_a_child_with_the_call_id(self) -> None:
        self.admission.end_fixture_owner(124)
        self.process(124, 123, "457", (sys.executable, "/scripts/direct/local_release_wait.py", self.call.call_id))
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            self.two_passes()
        self.assertEqual([row["wait"] for row in self.rows()], ["routing"])

    def test_routing_wait_sleep_names_its_call_in_its_environment(self) -> None:
        self.admission.end_fixture_owner(124)
        self.process(124, 123, "457", ("sleep", "1"), {"BUILDLOG_ROUTING_WAIT": self.call.call_id})
        with mock.patch.object(mac_idle, "notify_build_queue", return_value=True):
            self.two_passes()
        self.assertEqual([row["wait"] for row in self.rows()], ["routing"])

    def test_block_and_unreachable_backoff_stop_repairs(self) -> None:
        for name, text in (("block.json", "{}"), ("unreachable_until", "2000")):
            with self.subTest(name=name):
                path = self.paths.mac_state / name
                _ = path.write_text(text)
                self.two_passes()
                self.assertEqual(self.rows(), [])
                self.assertEqual(path.read_text(), text)
                path.unlink()

    def test_three_minutes_start_when_idle_is_first_seen(self) -> None:
        (self.paths.state / "idle.json").unlink()
        mac_idle.watch_once(self.paths, 1000)
        mac_idle.watch_once(self.paths, 1179)
        self.assertEqual(self.rows(), [])
        mac_idle.watch_once(self.paths, 1180)
        self.assertEqual(len(self.rows()), 1)

    def test_own_claim_work_restarts_the_idle_interval(self) -> None:
        _ = self.claim()
        with mock.patch.object(mac_idle, "notify_outage", return_value=True) as notify:
            mac_idle.watch_once(self.paths, 1180)
            notify.assert_called_once()
            _ = self.claim(work_idle_since=1200)
            mac_idle.watch_once(self.paths, 1240)
            self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1200)
            self.assertEqual(notify.call_count, 1)
            mac_idle.watch_once(self.paths, 1380)
            self.assertEqual(notify.call_count, 2)

    def test_new_claim_in_setup_starts_its_own_idle_interval(self) -> None:
        previous = self.claim()
        work_idle_since = 1200
        alert_at = work_idle_since + mac_idle_alert.read_idle_config().alert_seconds
        alert_path = self.paths.state / "alert.json"
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1179)
            _ = self.claim(name="new-claim", since=1190, work_idle_since=work_idle_since)
            mac_idle.watch_once(self.paths, work_idle_since + 30)
            self.assertEqual(fixture.count(), 0)
            self.assertEqual(mac_idle.read_record(alert_path)["since"], work_idle_since)

            previous.unlink()
            mac_idle.watch_once(self.paths, alert_at - 1)
            self.assertEqual(fixture.count(), 0)
            mac_idle.watch_once(self.paths, alert_at)
            self.assertEqual(fixture.count(), 1)
            mac_idle.watch_once(self.paths, alert_at + 1)
            self.assertEqual(fixture.count(), 1)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [f"mac-idle-showrunner-{work_idle_since}-{work_idle_since}"])
        self.assertEqual(mac_idle.read_record(alert_path)["since"], work_idle_since)

    def test_other_repository_claim_changes_send_one_message_for_the_idle_episode(self) -> None:
        work_idle_since = 1000
        _ = self.claim(work_idle_since=work_idle_since)
        saved_idle_since = datetime(2026, 11, 5, 12, 50, tzinfo=ZoneInfo("America/New_York")).timestamp()
        mac_idle.write_record(self.paths.state / "idle.json", {"since": saved_idle_since})
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, saved_idle_since + 600)
            other = self.claim(name="cargo-liner", since=saved_idle_since, working=True, remote=False)
            os.utime(other.parent, (saved_idle_since + 956, saved_idle_since + 956))
            mac_idle.watch_once(self.paths, saved_idle_since + 960)
            other.unlink()
            os.utime(other.parent, (saved_idle_since + 1000, saved_idle_since + 1000))
            mac_idle.watch_once(self.paths, saved_idle_since + 1140)
            self.assertEqual(fixture.count(), 1)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [f"mac-idle-showrunner-{work_idle_since}-{work_idle_since}"])
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], work_idle_since)

    def test_cause_and_holder_changes_send_new_messages_without_another_push(self) -> None:
        _ = self.claim()
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1600)
            self.block()
            mac_idle.watch_once(self.paths, 1660)
            mac_idle.watch_once(self.paths, 1720)
            self.assertEqual(fixture.count(), 2)
            self.block("release")
            mac_idle.watch_once(self.paths, 1780)
            mac_idle.watch_once(self.paths, 1840)
            self.assertEqual(fixture.count(), 3)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [
            "mac-idle-showrunner-1000-1000", "mac-idle-showrunner-1000-1660",
            "mac-idle-showrunner-1000-1780"])
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1000)

    def test_mac_work_ends_the_episode_and_new_idle_work_sends_a_new_message(self) -> None:
        _ = self.claim()
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1180)
            _ = self.claim(working=True)
            mac_idle.watch_once(self.paths, 1240)
            self.assertFalse((self.paths.state / "idle.json").exists())
            _ = self.claim(work_idle_since=1300)
            mac_idle.watch_once(self.paths, 1300)
            mac_idle.watch_once(self.paths, 1480)
            mac_idle.watch_once(self.paths, 1540)
            self.assertEqual(fixture.count(), 2)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [
            "mac-idle-showrunner-1000-1000", "mac-idle-showrunner-1300-1300"])

    def test_blocked_episode_ends_when_a_live_claim_records_mac_work(self) -> None:
        _ = self.claim()
        self.block()
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1600)
            _ = self.claim(work_idle_since=1700)
            mac_idle.watch_once(self.paths, 1740)
            self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1700)
            self.assertEqual(fixture.count(), 1)
            mac_idle.watch_once(self.paths, 1880)
            mac_idle.watch_once(self.paths, 2300)
            self.assertEqual(fixture.count(), 2)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [
            "mac-idle-showrunner-1000-1000", "mac-idle-showrunner-1700-1700"])

    def test_later_claim_that_sorts_first_starts_a_new_idle_interval(self) -> None:
        _ = self.claim(since=1100, work_idle_since=1100)
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1600)
            _ = self.claim(name="another-repository", since=1050, work_idle_since=1650)
            mac_idle.watch_once(self.paths, 1660)
            mac_idle.watch_once(self.paths, 1720)
            self.assertEqual(fixture.count(), 1)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), ["mac-idle-showrunner-1100-1100"])
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1650)

    def test_returning_cause_sends_a_new_message_in_the_same_episode(self) -> None:
        _ = self.claim()
        with self.outage_sender() as (fixture, push, run):
            mac_idle.watch_once(self.paths, 1600)
            self.block()
            mac_idle.watch_once(self.paths, 1660)
            (self.paths.mac_state / "block.json").unlink()
            mac_idle.watch_once(self.paths, 1720)
            mac_idle.watch_once(self.paths, 1780)
            self.assertEqual(fixture.count(), 3)
            push.assert_not_called()
        self.assertEqual(self.sent_keys(run), [
            "mac-idle-showrunner-1000-1000", "mac-idle-showrunner-1000-1660",
            "mac-idle-showrunner-1000-1720"])
        self.assertEqual(mac_idle.read_record(self.paths.state / "alert.json")["since"], 1000)

    def test_message_addresses_the_build_queue_duty_holder(self) -> None:
        with mock.patch.object(subprocess, "run",
              return_value=subprocess.CompletedProcess([], 1, "QUEUED: socket", "")) as run:
            self.assertTrue(mac_idle.notify_build_queue("Mac idle watch: idle_with_waiter"))
        run.assert_called_once()
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--to") + 1], BUILD_QUEUE_ADDRESS)
        self.assertEqual(command[command.index("--text") + 1], "Mac idle watch: idle_with_waiter")
        self.assertNotIn("user", command)

    def test_cases_reach_buildlog_index_and_schema(self) -> None:
        self.two_passes()
        _ = index.update()
        with closing(sqlite3.connect(index.index_path())) as connection:
            self.assertEqual(connection.execute("SELECT call_id, cause, action FROM mac_idle").fetchall(),
                             [(self.call.call_id, "missing_leave_hook", "recorded")])

    def test_memory_wait_reads_the_marker_when_its_normal_hook_is_empty(self) -> None:
        self.admission.free(0)
        self.admission.configure(running_pass_seconds=0.01, wait_reply_seconds=0.05)
        marker = self.root / "retry"
        def publish_marker(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Wait):
                _ = marker.write_text("retry\n")
            return reply
        self.admission.server.reply_filter = publish_marker
        command = '''
set -euo pipefail
source "$1"
BUILDLOG_MAC_IDLE_HOOK='test -f "$TEST_RETRY_MARKER"'
LINT_QUEUE_LEAVE_HOOK=''
buildlog_wait_for_memory cargo nextest run
test "$BUILDLOG_MEM_OUTCOME" = LeftQueue
'''
        with tempfile.TemporaryFile(mode="w+") as output, tempfile.TemporaryFile(mode="w+") as errors:
            process = self.enterContext(launch_process(["bash", "-c", command, "memory-marker-test",
                str(mac_idle.SCRIPTS / "lint/memory_gate.sh")], env={**memory_gate_shell_environment(),
                "TEST_RETRY_MARKER": str(marker)}, stdout=output, stderr=errors))
            expired = False
            try:
                _ = process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                expired = True
            finally:
                if process.returncode is None:
                    try:
                        send_process_group(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        _ = process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.fail("The marker test process did not stop within 3 seconds after SIGKILL.")
            _ = output.seek(0)
            _ = errors.seek(0)
            diagnostics = output.read() + errors.read()
        if expired:
            self.fail("the memory wait did not read the retry marker within 30 seconds\n" + diagnostics)
        self.assertEqual(process.returncode, 0, diagnostics)
        self.assertTrue(marker.exists())


if __name__ == "__main__":
    _ = unittest.main()
