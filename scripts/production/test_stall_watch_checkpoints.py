"""Stall watch tests for checkpoints."""
from __future__ import annotations

from collections.abc import Callable
import io
from contextlib import redirect_stderr, redirect_stdout
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo
from scripts.agents import detached_run_record, detached_runs, remote
from scripts.lib import unit_runs
from scripts.lib.main_push_lock import merge_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message.courier_result_test_support import SAVED, SUBMITTED
from scripts.production import showrunners
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import showrunner_relationship, unit_membership
from scripts.production import checkpoint_store, land_runs, stall_watch, stranded_checkpoints
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.worktree import worktree_records
from scripts.production.stall_watch_test_support import (
    CHECKPOINT_TICK_SECONDS, START, StallWatchFixture, setUpModule as setUpModule,
)


class StallWatchTests(StallWatchFixture):
    def open_checkpoint(self, at: float = START - 900) -> checkpoint_store.Checkpoint:
        _ = self.enterContext(mock.patch.object(stall_watch, "OWNER_MACHINE", local_machine()))
        checkout = self.root / "worktrees" / "unit-one"
        checkout.mkdir(parents=True, exist_ok=True)
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(checkout), "init", "-q", "-b", "main"],
                           env=git_environment, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        main = commit_repository(checkout, "Main", allow_empty=True, env=git_environment)
        for args in (("remote", "add", "origin", "."), ("checkout", "-qb", "checkpoint"),
                     ("update-ref", "refs/remotes/origin/main", main)):
            _ = subprocess.run(["git", "-C", str(checkout), *args], env=git_environment, capture_output=True,
                               check=True, timeout=TEST_HANG_GUARD_SECS)
        commit = commit_repository(checkout, "Checkpoint", allow_empty=True, env=git_environment)
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text("[]")
        self.environment["GATE_STATE_DIR"] = str(gate)
        owner = unit_membership("showrunner", "unit-one")
        record = checkpoint_store.Checkpoint(owner.id, "delivery", commit, at, checkout, "delivery-event")
        self.assertTrue(checkpoint_store.save(self.state, record))
        return record

    def checkpoint_main(self, checkout: Path, commit: str) -> None:
        _ = subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/heads/main", commit],
                           env=fixture_git_environment(self.root), capture_output=True, text=True, check=True,
                           timeout=TEST_HANG_GUARD_SECS)

    def checkpoint_records(self) -> list[checkpoint_store.Checkpoint]:
        records, problems = checkpoint_store.read_all(self.state)
        self.assertEqual(problems, [])
        return records

    def checkpoint_stall_seconds(self) -> float:
        return showrunners.load_settings_from(self.config)["stall_minutes"] * 60

    def checkpoint_notices(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:checkpoint:")]

    def check_checkpoint_tick(self, now: float) -> None:
        result = self.tick(now)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def save_checkpoint_gate(self, folder: Path, unit_id: str, name: str, started: float, end: float,
                             *, stamped: bool = False) -> None:
        runs = folder / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True, exist_ok=True)
        run_id = f"{name}@{unit_id}"
        log = runs / f"{run_id}.log"
        _ = log.write_text("Gate output\n")
        os.utime(log, (end, end))
        gate: detached_run_record.RunRecord = {
            "run_id": run_id, "status": "running", "session_dir": str(folder), "worker": "director",
            "staff_id": unit_id, "label": "gate", "command": ["scripts/lib/py", "scripts/production/gate.py"],
            "log": str(log), "started_at": started, "pid": 0, "director_dir": str(folder), "done_message_file": "",
        }
        if stamped:
            gate["status"] = "finished"
            gate["finished_at"] = datetime.fromtimestamp(end, ZoneInfo("UTC")).isoformat(timespec="microseconds")
        _ = (runs / f"{run_id}.json").write_text(json.dumps(gate))

    def test_checkpoint_notice_waits_during_twenty_minutes_of_gate_work(self) -> None:
        record = self.open_checkpoint(START)
        stall = int(self.checkpoint_stall_seconds())
        live = detached_runs.GateActivity(live=True)
        with mock.patch.object(detached_runs, "unit_gate_activity", return_value=live) as activity:
            self.check_checkpoint_tick(START + stall)
            activity.assert_not_called()
            last_tick = START + 20 * 60
            for now in range(START + stall + CHECKPOINT_TICK_SECONDS, last_tick + 1, CHECKPOINT_TICK_SECONDS):
                self.check_checkpoint_tick(now)
                self.assertEqual(self.checkpoint_notices(), [])
            activity.assert_called_with(record.unit_id)
        self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=last_tick, gate_active=True)])

    def test_checkpoint_notice_waits_from_the_saved_gate_finish(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        finished = START + 3 * interval / 2
        first_due = START + stall + 2 * interval
        with mock.patch.object(detached_runs, "unit_gate_activity",
                               return_value=detached_runs.GateActivity(finished_at=finished)):
            self.check_checkpoint_tick(first_due - interval)
            self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=finished)])
            self.check_checkpoint_tick(first_due)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(first_due + interval)
        notices = self.checkpoint_notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("from 2026-10-06 12:00 PDT", notices[0]["text"])
        self.assertEqual(self.checkpoint_records()[0].reported, first_due + interval)

    def test_checkpoint_notice_survives_an_unreadable_gate_record(self) -> None:
        record = self.open_checkpoint(START)
        folder = self.root / "gate-runs"
        runs = folder / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True)
        damaged = runs / f"damaged@{record.unit_id}.json"
        _ = damaged.write_text("[]\n")
        due = START + self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        diagnostic = f"stall-watch: checkpoint: {damaged}: worker state unreadable: expected a JSON object"
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(due)
            first = self.tick(due + interval)
            self.assertEqual((first.returncode, first.stderr.splitlines()), (0, [diagnostic]))
            self.assertEqual(self.checkpoint_notices(), [])
            second = self.tick(due + 2 * interval)
            self.assertEqual((second.returncode, second.stderr.splitlines()), (0, [diagnostic]))
        self.assertEqual(len(self.checkpoint_notices()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, due + 2 * interval)

    def test_checkpoint_notice_waits_until_overlapping_gates_end(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        detected = START + stall + 3 * interval
        ended = record._replace(gate_seen=detected)
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, record.unit_id, "stamped", START, detected - 3 * interval / 2, stamped=True)
        self.save_checkpoint_gate(folder, record.unit_id, "unstamped", START + interval, detected - interval / 2)
        with mock.patch.object(detached_runs, "unit_gate_activity", return_value=detached_runs.GateActivity(live=True)):
            self.check_checkpoint_tick(detected - 2 * interval)
        live, = self.checkpoint_records()
        self.assertEqual(stall_watch.checkpoint_gate_observation(live, detached_runs.GateActivity(), detected), ended)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(detected)
            self.assertEqual(self.checkpoint_records(), [ended])
            self.check_checkpoint_tick(detected + stall)
            self.check_checkpoint_tick(detected + stall + interval)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(detected + stall + 2 * interval)
        self.assertEqual(len(self.checkpoint_notices()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, detected + stall + 2 * interval)

    def test_first_gate_check_uses_the_log_time_of_a_dead_gate(self) -> None:
        record = self.open_checkpoint(START)
        stall = self.checkpoint_stall_seconds()
        interval = CHECKPOINT_TICK_SECONDS
        finished = START + 3 * interval / 2
        first_due = START + stall + 2 * interval
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, record.unit_id, "unstamped", START - interval, finished)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(first_due - interval)
            self.assertEqual(self.checkpoint_records(), [record._replace(gate_seen=finished)])
            self.check_checkpoint_tick(first_due)
            self.assertEqual(self.checkpoint_notices(), [])
            reported = first_due + interval
            self.check_checkpoint_tick(reported)
        self.assertEqual(len(self.checkpoint_notices()), 1)
        saved, = self.checkpoint_records()
        self.assertEqual((saved.gate_seen, saved.reported), (finished, reported))

    def test_checkpoint_notice_keeps_its_time_after_an_earlier_dead_gate(self) -> None:
        interval = CHECKPOINT_TICK_SECONDS
        first = self.open_checkpoint(START)
        later = first._replace(phase="later", event_id="later-event", time=START + 2 * interval)
        self.assertTrue(checkpoint_store.save(self.state, later))
        finished = START + interval
        due = finished + self.checkpoint_stall_seconds() + interval
        folder = self.root / "gate-runs"
        self.save_checkpoint_gate(folder, first.unit_id, "unstamped", START - interval, finished)
        with mock.patch.object(detached_runs, "director_run_folder", return_value=folder):
            self.check_checkpoint_tick(due - interval)
            self.assertCountEqual(self.checkpoint_records(), [first._replace(gate_seen=finished), later])
            self.check_checkpoint_tick(due)
            self.assertEqual(self.checkpoint_notices(), [])
            self.check_checkpoint_tick(due + interval)
            observed = {record.phase: record for record in self.checkpoint_records()}
            self.assertEqual(observed[first.phase].reported, due + interval)
            self.assertIsNone(observed[later.phase].reported)
            self.check_checkpoint_tick(due + 2 * interval)
        self.assertEqual(len(self.checkpoint_notices()), 2)
        observed = {record.phase: record for record in self.checkpoint_records()}
        self.assertIsNone(observed[later.phase].gate_seen)
        self.assertEqual(observed[later.phase].reported, due + 2 * interval)

    def test_checkpoint_fetches_only_when_ready_and_sends_one_group(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        record = self.open_checkpoint(START - 510)
        second = record._replace(phase="second", event_id="second-event")
        reported = record._replace(phase="reported", event_id="reported-event", reported=START - 60)
        self.assertTrue(checkpoint_store.update(self.state, record, None))
        history = self.root / "history"
        runs = history / "runs"
        runs.mkdir(parents=True)
        start = {"event_type": "run_started", unit_runs.OWNER_FIELD: record.unit_id}
        events = [{"event_type": "checkpoint", "phase_id": item.phase, "checkpoint_commit": item.commit,
                   "timestamp_epoch": item.time, "event_id": item.event_id, "checkpoint_repository": str(item.repository)}
                  for item in (record, second)]
        _ = (runs / "run.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (start, *events)))
        with (mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(history)}), redirect_stdout(io.StringIO())):
            self.assertEqual(stranded_checkpoints.seed(self.state), 0)
        self.assertCountEqual(self.checkpoint_records(), (record, second))
        self.assertTrue(checkpoint_store.save(self.state, reported))
        with mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch:
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
            fetch.assert_not_called()
            self.assertEqual(self.sent(), [])
            self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "REFUSED: fixture refused"
            self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "2"
            result = self.tick(START + 180)
            self.assertIn("fixture refused", result.stderr)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(sum(item.reported is not None for item in self.checkpoint_records()), 1)
            del self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"]
            del self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"]
            result = self.tick(START + 240)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(self.sent()[0]["text"], self.sent()[1]["text"])
            self.assertIn("unit-one phase delivery", self.sent()[1]["text"])
            self.assertIn("unit-one phase second", self.sent()[1]["text"])
            self.assertNotIn("phase reported", self.sent()[1]["text"])
            result = self.tick(START + 300)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(self.sent()), 2)
        self.assertCountEqual([item.reported for item in self.checkpoint_records()], [START - 60, START + 240, START + 240])

    def test_checkpoint_waits_for_a_carrier_in_the_line_to_leave(self) -> None:
        record = self.open_checkpoint()
        carrier = commit_repository(record.repository, "Carrier", allow_empty=True,
                                    env=fixture_git_environment(self.root))
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        main = subprocess.check_output(["git", "-C", str(record.repository), "rev-parse", "main"],
                                       text=True, timeout=TEST_HANG_GUARD_SECS).strip()
        unrelated = {"commits": [main], "batch": ""}
        _ = line.write_text(json.dumps([unrelated, {"commits": [carrier], "batch": ""}]))
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertIsNone(self.checkpoint_records()[0].reported)
        _ = line.write_text(json.dumps([unrelated]))
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.checkpoint_records()[0].reported, START + 120)

    def test_checkpoint_waits_for_a_readable_merge_line_on_natedev(self) -> None:
        record = self.open_checkpoint()
        later_commit = commit_repository(record.repository, "Unmerged checkpoint", allow_empty=True,
                                         env=fixture_git_environment(self.root))
        later = record._replace(phase="later", commit=later_commit, event_id="later-event")
        self.assertTrue(checkpoint_store.save(self.state, later))
        self.checkpoint_main(record.repository, record.commit)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        line.unlink()
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")):
            result = self.tick(START + 60)
            self.assertEqual(result.returncode, 0)
            self.assertIn("merge line unavailable", result.stderr)
            _ = line.write_text("{")
            result = self.tick(START + 120)
            self.assertEqual(result.returncode, 0)
            self.assertIn("Expecting", result.stderr)
        self.assertCountEqual([item.event_id for item in self.checkpoint_records()], [record.event_id, later.event_id])
        self.assertEqual(self.sent(), [])
        _ = line.write_text("[]")
        result = self.tick(START + 180)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        pending, = self.checkpoint_records()
        self.assertEqual(pending.event_id, later.event_id)

    def test_mac_skips_the_checkpoint_pass(self) -> None:
        with (mock.patch.object(remote, "local_machine", return_value="mac"),
              mock.patch.object(stall_watch, "run_checkpoint_pass") as run):
            stall_watch.checkpoint_tick(START, deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
        run.assert_not_called()

    def test_retired_checkpoint_notifies_the_repository_showrunner_once(self) -> None:
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="00000000-0000-0000-0000-000000000009")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        fetch.assert_called_once()
        notice, = self.sent()
        self.assertIn(retired.unit_id, notice["text"])
        self.assertEqual(notice["to"], f"uds:{self.root / (showrunner_relationship('showrunner').current_session + '.sock')}")
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_retired_checkpoint_notifies_each_repository_showrunner(self) -> None:
        self.configure({"showrunner": ["unit-one"], "second": []})
        second = showrunner_relationship("second")
        second_socket = self.record_session(os.getpid() + 1_000_001, second.current_session, second.name)
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="00000000-0000-0000-0000-000000000009")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        fetch.assert_called_once()
        notices = self.sent()
        self.assertCountEqual([notice["to"] for notice in notices], [
            f"uds:{self.root / (showrunner_relationship('showrunner').current_session + '.sock')}",
            f"uds:{second_socket}",
        ])
        self.assertEqual(len({notice["key"] for notice in notices}), 2)
        self.assertTrue(all(retired.unit_id in notice["text"] for notice in notices))
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_shared_checkpoint_completes_when_one_owner_has_no_route(self) -> None:
        self.configure({"showrunner": ["unit-one"], "unrouted": []})
        original = self.open_checkpoint()
        self.assertTrue(checkpoint_store.update(self.state, original, None))
        retired = original._replace(unit_id="retired")
        self.assertTrue(checkpoint_store.save(self.state, retired))
        owner = showrunner_relationship("showrunner").id
        recipient = stall_watch.CheckpointRecipient(f"staff:{owner}", ZoneInfo("UTC"))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=retired.repository)),
              mock.patch.object(stall_watch, "checkpoint_routes", return_value={owner: recipient}),
              mock.patch.object(stranded_checkpoints, "refresh_main", wraps=stranded_checkpoints.refresh_main) as fetch):
            errors: list[str] = []
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0)
                errors.extend(result.stderr.splitlines())
        self.assertEqual(errors, ["stall-watch: checkpoint: retired: no route to unrouted"])
        fetch.assert_called_once()
        notice, = self.sent()
        self.assertEqual(notice["to"], f"staff:{owner}")
        record, = self.checkpoint_records()
        self.assertEqual(record.reported, START + 60)

    def test_checkpoint_skips_a_bad_file_and_missing_commit(self) -> None:
        record = self.open_checkpoint()
        missing = record._replace(phase="missing", commit="f" * 40, event_id="missing-event")
        self.assertTrue(checkpoint_store.save(self.state, missing))
        broken = self.state / "checkpoints" / "broken.json"
        _ = broken.write_text("{")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0)
        self.assertIn(str(broken), result.stderr)
        self.assertIn("missing checkpoint", result.stderr)
        notice, = self.sent()
        self.assertIn("phase delivery", notice["text"])
        self.assertNotIn("phase missing", notice["text"])

    def test_checkpoint_group_uses_the_configured_byte_limit(self) -> None:
        record = self.open_checkpoint()
        limit = 180
        self.checkpoint_send_settings(batch_bytes=limit)
        for index in range(3):
            item = record._replace(phase=f"phase-{index}-編", event_id=f"event-{index}")
            self.assertTrue(checkpoint_store.save(self.state, item))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertLessEqual(len(notice["text"].encode()), limit)
        self.assertTrue(notice["text"].endswith("3 more checkpoints."))
        self.assertTrue(all(item.reported == START + 60 for item in self.checkpoint_records()))

    def test_checkpoint_group_sends_a_compact_notice_at_40_bytes(self) -> None:
        record = self.open_checkpoint()
        self.checkpoint_send_settings(batch_bytes=40)
        other = record._replace(phase="長い-checkpoint-phase", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, other))
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertLessEqual(len(notice["text"].encode()), 40)
        self.assertEqual(notice["text"], f"Checkpoint {record.commit[:9]} +1 more.")
        self.assertTrue(all(item.reported == START + 60 for item in self.checkpoint_records()))

    def test_checkpoint_pass_kills_a_child_blocked_in_a_file_read(self) -> None:
        marker = self.root / "checkpoint-read-started"
        script = """
import signal
import sys
from pathlib import Path
from scripts.production import checkpoint_store, stall_watch

marker = Path(sys.argv[1])

def blocked_read(_state_dir):
    marker.touch()
    signal.pause()
    raise AssertionError("The file read returned.")

checkpoint_store.read_all = blocked_read
sys.argv = [stall_watch.__file__, *sys.argv[2:]]
raise SystemExit(stall_watch.main())
"""
        processes: list[subprocess.Popen[str]] = []
        real_start = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def start(command: list[str], *arguments: object, **options: object) -> subprocess.Popen[str]:
            self.assertEqual(command[-2], "checkpoint-pass")
            self.assertIs(options["start_new_session"], True)
            child = real_start([sys.executable, "-c", script, str(marker), *command[-2:]], *arguments, **options)
            processes.append(child)
            self.addCleanup(child.wait, timeout=TEST_HANG_GUARD_SECS)
            self.addCleanup(child.kill)
            return child

        errors = io.StringIO()
        began = time.monotonic()
        deadline = began + 5
        with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
              mock.patch.object(checkpoint_store, "read_all",
                                side_effect=AssertionError("The parent read the checkpoint files.")),
              mock.patch.object(subprocess, "Popen", side_effect=start)):
            stall_watch.run_checkpoint_pass(START, inspection_deadline=began + 3,
                                            deadline=deadline, cleanup_seconds=1)
        child, = processes
        self.assertTrue(marker.exists(), errors.getvalue())
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertIn("timeout", errors.getvalue())
        self.assertLessEqual(time.monotonic(), deadline)

    def test_checkpoint_pass_reserves_time_and_rotates_past_slow_repositories(self) -> None:
        record = self.open_checkpoint()
        for phase in ("second", "third"):
            other = record._replace(phase=phase, repository=self.root / phase, event_id=phase)
            self.assertTrue(checkpoint_store.save(self.state, other))
        self.assertEqual(self.tick(START).returncode, 0)
        order = [item.repository for item in self.checkpoint_records()]
        attempts: list[Path] = []
        now = 0.0

        def slow_fetch(repository: Path, deadline: float) -> None:
            nonlocal now
            attempts.append(repository)
            now = deadline
            raise subprocess.TimeoutExpired("git fetch", deadline)

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(stranded_checkpoints, "known_tips", return_value=(record.commit,)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=slow_fetch),
              redirect_stderr(io.StringIO())):
            self.assertEqual(stall_watch.checkpoint_deliveries(START + 60, 5, deadline=20), [])
            self.assertEqual(attempts, order[:2])
            self.assertEqual(stall_watch.checkpoint_deliveries(START + 120, 5, deadline=40), [])
            self.assertEqual(attempts[2:], [order[2], order[0]])

        pane_deadlines: list[float] = []
        elapsed = 0.0
        processes = stall_watch.processes
        send_all = stall_watch.send_all

        def snapshot(*, deadline: float, limits: stall_watch.SenderLimits) -> object:
            pane_deadlines.append(deadline)
            return processes(deadline=deadline, limits=limits)

        def exhaust_inspection(_work: object) -> list[stall_watch.PaneInspection]:
            nonlocal elapsed
            start.assert_not_called()
            elapsed = pane_deadlines[0]
            return []

        def exhaust_delivery(pending: list[stall_watch.Delivery], at: float, *,
                             deadline: float, limits: stall_watch.SenderLimits) -> None:
            nonlocal elapsed
            start.assert_not_called()
            self.assertEqual(deadline, 110)
            send_all(pending, at, deadline=deadline, limits=limits)
            elapsed = deadline

        with (mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(showrunners, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(stall_watch, "processes", side_effect=snapshot),
              mock.patch.object(stall_watch, "inspection_order", side_effect=exhaust_inspection),
              mock.patch.object(stall_watch, "send_all", side_effect=exhaust_delivery),
              mock.patch.object(stranded_checkpoints, "known_tips", return_value=(record.commit,)),
              mock.patch.object(stranded_checkpoints, "refresh_main"),
              mock.patch.object(stranded_checkpoints, "contains", return_value=False),
              mock.patch.object(stall_watch, "start_checkpoint_pass", wraps=stall_watch.start_checkpoint_pass) as start):
            result = self.tick(START + 180)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pane_deadlines, [100])
        start.assert_called_once()
        self.assertGreater(cast(float, start.call_args.kwargs["inspection_deadline"]), elapsed)
        self.assertLess(cast(float, start.call_args.kwargs["deadline"]), 120)
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_ignores_an_unreadable_foreign_batch(self) -> None:
        record = self.open_checkpoint()
        foreign = self.root / "foreign"
        foreign.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(foreign)], env=fixture_git_environment(self.root),
                           capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        rows: list[dict[str, str | list[str]]] = [
            {"destination": "foreign", "commits": [], "batch": str(self.root / "missing")},
            {"destination": "showrunner", "commits": [], "batch": str(self.root / "also-missing")},
        ]
        _ = line.write_text(json.dumps(rows))

        def production(name: str, **_options: object) -> object:
            return mock.Mock(checkout=foreign if name == "foreign" else record.repository)

        with mock.patch.object(stall_watch, "read_production", side_effect=production):
            self.assertEqual(self.tick(START).returncode, 0)
            result = self.tick(START + 60)
            self.assertIn("also-missing: cannot read merge batch", result.stderr)
            self.assertNotIn("/missing: cannot read merge batch", result.stderr)
            self.assertEqual(self.sent(), [])
            _ = line.write_text(json.dumps(rows[:1]))
            result = self.tick(START + 120)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_checks_a_carrier_in_the_destination_clone(self) -> None:
        record = self.open_checkpoint()
        clone = self.root / "destination"
        git_env = fixture_git_environment(self.root)
        for command in (["git", "clone", "-q", "-b", "checkpoint", str(record.repository), str(clone)],
                        ["git", "-C", str(record.repository), "remote", "set-url", "origin", str(record.repository)]):
            _ = subprocess.run(command, env=git_env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        carrier = commit_repository(clone, "Carrier in destination", allow_empty=True, env=git_env)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [carrier]}]))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=clone)):
            self.assertEqual(self.tick(START).returncode, 0)
            result = self.tick(START + 60)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(self.sent(), [])
            self.checkpoint_main(record.repository, record.commit)
            stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertTrue(checkpoint_store.save(self.state, record._replace(
                phase="reported", event_id="reported", reported=START)))
            _ = line.write_text("[]")
            result = self.tick(START + 120)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(self.checkpoint_records(), [])
            self.assertEqual(self.sent(), [])

    def test_checkpoint_waits_for_an_active_bump_claim(self) -> None:
        record = self.open_checkpoint()
        claim = Path(self.environment["GATE_STATE_DIR"]) / "bump-claim.json"
        _ = claim.write_text(json.dumps({"merged": False, "row": {
            "destination": "showrunner", "commits": [record.commit], "batch": "",
        }}))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        claim.unlink()
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_retries_an_unconfirmed_reply_and_accepts_a_durable_handoff(self) -> None:
        record = self.open_checkpoint()
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = ""
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertIsNone(self.checkpoint_records()[0].reported)
        self.assertEqual(len(self.sent()), 1)

        held = record._replace(phase="held", event_id="held")
        self.assertTrue(checkpoint_store.save(self.state, held))
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "KEPT: fixture kept"
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual({item.phase: item.reported for item in self.checkpoint_records()},
                         {"delivery": START + 120, "held": START + 180})

    def test_a_checkpoint_report_that_the_courier_accepted_gets_no_second_send(self) -> None:
        for result in (SAVED, SUBMITTED):
            with self.subTest(text=result.text):
                self.assertTrue(stall_watch.checkpoint_send_accepted(
                    subprocess.CompletedProcess([], result.exit_code, result.text, "")))
        _ = self.open_checkpoint()
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = SAVED.text
        for at in (START, START + 60, START + 120):
            self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual([item.reported for item in self.checkpoint_records()], [START + 60])
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_retries_every_group_member_after_send_times_out(self) -> None:
        record = self.open_checkpoint()
        second = record._replace(phase="second", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, second))
        identity = showrunner_relationship("showrunner").id
        recipients = {identity: stall_watch.CheckpointRecipient(f"staff:{identity}", ZoneInfo("UTC"))}
        self.checkpoint_send_settings()
        with (mock.patch.dict(os.environ, {**self.environment, "CONF_DIR": str(self.root)}),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("recipient lookup", 1)) as run,
              redirect_stderr(io.StringIO()) as errors):
            stall_watch.send_checkpoints([record, second], recipients, START,
                                         deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertIn("recipient lookup", errors.getvalue())
            self.assertCountEqual(self.checkpoint_records(), [record, second])
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 0, "SKIPPED: the earlier copy has durable acceptance", "")
            stall_watch.send_checkpoints([second, record], recipients, START + 60,
                                         deadline=time.monotonic() + TEST_HANG_GUARD_SECS)
            self.assertEqual(run.call_count, 2)
            first, second_call = (cast(list[str], call.args[0]) for call in run.call_args_list)
            self.assertEqual(first[first.index("--key") + 1], second_call[second_call.index("--key") + 1])
        self.assertEqual([item.reported for item in self.checkpoint_records()], [START + 60, START + 60])

    def test_checkpoint_verifies_each_group_member_before_send(self) -> None:
        record = self.open_checkpoint()
        second = record._replace(phase="second", event_id="second")
        self.assertTrue(checkpoint_store.save(self.state, second))
        self.assertEqual(self.tick(START).returncode, 0)
        update = checkpoint_store.update

        def partial(state: Path, expected: checkpoint_store.Checkpoint,
                    replacement: checkpoint_store.Checkpoint | None) -> bool:
            if expected.phase == second.phase and replacement == expected:
                raise OSError("fixture report check failed")
            return update(state, expected, replacement)

        with mock.patch.object(checkpoint_store, "update", side_effect=partial):
            self.assertIn("fixture report check failed", self.tick(START + 60).stderr)
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))
        self.assertEqual(self.sent(), [])
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        notice, = self.sent()
        self.assertIn("phase delivery", notice["text"])
        self.assertIn("phase second", notice["text"])
        self.assertTrue(all(item.reported == START + 120 for item in self.checkpoint_records()))

    def test_checkpoint_rechecks_the_merge_line_and_main_after_a_send_refusal(self) -> None:
        record = self.open_checkpoint()
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(record.repository), "checkout", "-qb", "queued", "main"],
                           env=git_environment, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        later_commit = commit_repository(record.repository, "Queued checkpoint", allow_empty=True,
                                         env=git_environment)
        queued = record._replace(phase="queued", commit=later_commit, event_id="queued")
        self.assertTrue(checkpoint_store.save(self.state, queued))
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "FAILED: delivery did not start. fixture refused"
        self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "3"
        self.assertIn("fixture refused", self.tick(START + 60).stderr)
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))

        self.checkpoint_main(record.repository, record.commit)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [later_commit]}]))
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        pending, = self.checkpoint_records()
        self.assertEqual(pending.event_id, queued.event_id)
        self.assertIsNone(pending.reported)

    def test_checkpoint_names_the_first_member_and_clears_a_repeat_guard_hold(self) -> None:
        record = self.open_checkpoint()
        limit = 140
        self.checkpoint_send_settings(batch_bytes=limit)
        self.assertTrue(checkpoint_store.save(self.state, record._replace(phase="one", event_id="one")))
        self.assertEqual(self.tick(START).returncode, 0)
        self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"] = "HELD: repeat guard: copy 4 held; owner notice queued"
        self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"] = "4"
        self.assertIn("repeat guard", self.tick(START + 60).stderr)
        original, = self.sent()
        self.assertIn(record.commit, original["text"])
        self.assertTrue(original["text"].endswith("1 more checkpoints."))
        self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))

        for item in self.checkpoint_records():
            self.assertTrue(checkpoint_store.update(self.state, item, None))
        for phase in ("two", "three"):
            self.assertTrue(checkpoint_store.save(self.state, record._replace(phase=phase, event_id=phase)))
        del self.environment["STALL_TEST_CHECKPOINT_SEND_REPLY"]
        del self.environment["STALL_TEST_CHECKPOINT_SEND_STATUS"]
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        newer = self.sent()[-1]["text"]
        self.assertNotEqual(newer, original["text"])
        self.assertIn(record.commit, newer)
        self.assertTrue(newer.endswith("1 more checkpoints."))
        self.assertLessEqual(len(newer.encode()), limit)
        self.assertTrue(all(item.reported == START + 180 for item in self.checkpoint_records()))

    def test_checkpoint_bounds_send_and_rotates_the_first_showrunner(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one"], "other": ["unit-two"]})
        record = self.open_checkpoint()
        other = record._replace(unit_id=unit_membership("other", "unit-two").id, event_id="other")
        self.assertTrue(checkpoint_store.save(self.state, other))
        identities = sorted(showrunner_relationship(name).id for name in ("showrunner", "other"))
        recipients = {identity: stall_watch.CheckpointRecipient(f"staff:{identity}", ZoneInfo("UTC"))
                      for identity in identities}
        self.checkpoint_send_settings(timeout=4)
        now = 0.0
        calls: list[str] = []

        def send(command: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal now
            calls.append(command[command.index("--to") + 1])
            self.assertEqual(timeout, 4)
            if len(calls) == 1:
                self.assertTrue(all(item.reported is None for item in self.checkpoint_records()))
                now += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "SENT: fixture", "")

        with (mock.patch.dict(os.environ, {**self.environment, "CONF_DIR": str(self.root)}),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(subprocess, "run", side_effect=send),
              redirect_stderr(io.StringIO())):
            stall_watch.send_checkpoints([record, other], recipients, START, deadline=10)
            self.assertEqual(calls, [f"staff:{identity}" for identity in identities])
            self.assertCountEqual([item.reported for item in self.checkpoint_records()], [None, START])
            fresh = [item._replace(phase="next", event_id=item.event_id + "-next") for item in (record, other)]
            for item in fresh:
                self.assertTrue(checkpoint_store.save(self.state, item))
            stall_watch.send_checkpoints(fresh, recipients, START + 60, deadline=14)
            self.assertEqual(calls[2:], [f"staff:{identity}" for identity in reversed(identities)])

    def test_checkpoint_defers_a_queue_row_with_unknown_scope(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"destination": [], "commits": ["f" * 40], "batch": ""},
            {"destination": "showrunner", "commits": [], "batch": str(self.root / "missing")},
        ]))
        with mock.patch.dict(os.environ, self.environment):
            rows = stranded_checkpoints.merge_rows().rows
        assert rows is not None
        self.assertIn("invalid destination", rows[0].problem)
        self.assertIn("cannot read merge batch", rows[1].problem)
        with mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)):
            self.assertEqual(self.tick(START).returncode, 0)
            self.assertIn("invalid destination", self.tick(START + 60).stderr)
        self.assertEqual(self.sent(), [])
        # A kept place names no commit, so it is no fault of the line.
        _ = line.write_text('[{"label": "alpha p1", "commits": [], "batch": "", "kept_for": "alpha"}]')
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_caches_a_destination_timeout_and_defers_every_record(self) -> None:
        record = self.open_checkpoint()
        foreign = self.root / "foreign"
        main = subprocess.check_output(["git", "-C", str(record.repository), "rev-parse", "main"],
                                       text=True, timeout=TEST_HANG_GUARD_SECS).strip()
        reported = record._replace(phase="reported", commit=main, event_id="reported", reported=START)
        self.assertTrue(checkpoint_store.save(self.state, reported))
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "foreign", "commits": ["f" * 40]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        attempts: list[Path] = []

        def timed_out(path: Path, deadline: float) -> stranded_checkpoints.Repository:
            self.assertGreater(deadline, time.monotonic())
            attempts.append(path)
            raise subprocess.TimeoutExpired("foreign identity", 1)

        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=foreign)),
              mock.patch.object(stranded_checkpoints, "repository_identity", side_effect=timed_out),
              mock.patch.object(stranded_checkpoints, "contains", wraps=stranded_checkpoints.contains) as contains):
            result = self.tick(START + 60)
        self.assertIn("foreign identity", result.stderr)
        self.assertEqual(attempts, [foreign])
        self.assertEqual(contains.call_count, 1)
        self.assertEqual(self.sent(), [])
        self.assertCountEqual([item.event_id for item in self.checkpoint_records()], [record.event_id, reported.event_id])

    def test_checkpoint_defers_when_an_alternate_destination_document_is_unreadable(self) -> None:
        record = self.open_checkpoint()
        clone = self.root / "alternate"
        git_env = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "clone", "-q", "-b", "checkpoint", str(record.repository), str(clone)],
                           env=git_env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        carrier = commit_repository(clone, "Carrier in alternate destination", allow_empty=True, env=git_env)
        self.assertEqual(stranded_checkpoints.known_tips(record.repository, (carrier,),
                                                         time.monotonic() + TEST_HANG_GUARD_SECS), ())
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "alternate", "commits": [carrier]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stall_watch, "read_production", side_effect=OSError("fixture document unreadable")):
            result = self.tick(START + 60)
        self.assertIn("fixture document unreadable", result.stderr)
        self.assertIsNone(self.checkpoint_records()[0].reported)
        self.assertEqual(self.sent(), [])
        _ = line.write_text("[]")
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_discards_a_voided_file_when_history_is_unreadable(self) -> None:
        record = self.open_checkpoint()
        event = {"phase_id": record.phase, "checkpoint_commit": record.commit, "event_id": record.event_id}

        def unreadable() -> checkpoint_store.Checkpoint | None:
            raise ValueError("fixture ledger unreadable")

        with self.assertRaisesRegex(ValueError, "fixture ledger unreadable"):
            checkpoint_store.replace_void(self.state, record.unit_id, event, unreadable)
        self.assertEqual(self.checkpoint_records(), [])
        for at in (START, START + 60):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        replacement = record._replace(event_id="replacement", time=record.time + 1)
        self.assertTrue(checkpoint_store.save(self.state, replacement))
        self.assertEqual(self.checkpoint_records(), [replacement])
        for at in (START + 120, START + 180):
            result = self.tick(at)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)

    def test_checkpoint_closes_a_reported_record_on_main_with_an_unreadable_batch(self) -> None:
        record = self.open_checkpoint()
        reported = record._replace(reported=START)
        self.assertTrue(checkpoint_store.update(self.state, record, reported))
        self.checkpoint_main(record.repository, record.commit)
        stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [],
                                         "batch": str(self.root / "missing")}]))
        with (mock.patch.object(stall_watch, "read_production", return_value=mock.Mock(checkout=record.repository)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")),
              mock.patch.object(stranded_checkpoints, "known_tips", side_effect=AssertionError("checked queue ancestry"))):
            result = self.tick(START + 60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.checkpoint_records(), [])
        self.assertEqual(self.sent(), [])

    def test_checkpoint_defers_every_record_during_a_direct_land(self) -> None:
        record = self.open_checkpoint()
        main, = subprocess.check_output(
            ["git", "-C", str(record.repository), "rev-parse", "main"],
            text=True, timeout=TEST_HANG_GUARD_SECS).splitlines()
        reported = record._replace(phase="reported", commit=main, event_id="reported", reported=START)
        self.assertTrue(checkpoint_store.save(self.state, reported))
        direct: land_runs.LandRecord = {"pid": 1, "start": "fixture", "commits": ["f" * 40]}
        with (mock.patch.object(land_runs, "running_land_records", return_value=(direct,)),
              mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched during land"))):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr.splitlines(), [
                    "stall-watch: checkpoint: an active land has no verified destination",
                ])
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.checkpoint_records()), 2)
        result = self.tick(START + 120)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual([item.phase for item in self.checkpoint_records()], ["delivery"])

    def test_direct_land_defers_only_its_repository(self) -> None:
        record = self.open_checkpoint()
        self.checkpoint_main(record.repository, record.commit)
        stranded_checkpoints.refresh_main(record.repository, time.monotonic() + TEST_HANG_GUARD_SECS)
        closing = record._replace(phase="closing", reported=START, event_id="closing")
        self.assertTrue(checkpoint_store.save(self.state, closing))
        other = self.root / "other-checkout"
        env = fixture_git_environment(self.root)
        for command in (["git", "init", "-qb", "main", str(other)],
                        ["git", "-C", str(other), "remote", "add", "origin", "."]):
            _ = subprocess.run(command, env=env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        base = commit_repository(other, "Other main", allow_empty=True, env=env)
        _ = subprocess.run(["git", "-C", str(other), "switch", "-qc", "checkpoint", base],
                           env=env, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        unrelated = record._replace(repository=other, phase="other", event_id="other",
                                     commit=commit_repository(other, "Other checkpoint", allow_empty=True, env=env))
        self.assertTrue(checkpoint_store.save(self.state, unrelated))
        with (mock.patch.dict(os.environ, self.environment), merge_lock(record.repository, "showrunner"),
              land_runs.landing(["f" * 40])):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertCountEqual([(item.phase, item.reported) for item in self.checkpoint_records()],
                                  [("closing", START), ("delivery", None), ("other", START + 60)])
        notice, = self.sent()
        self.assertIn("phase other", notice["text"])
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual([item.phase for item in self.checkpoint_records()], ["other"])

    def test_checkpoint_checks_exact_hashes_before_loading_any_destination(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([
            {"destination": "showrunner", "commits": ["f" * 40]},
            {"destination": "another-showrunner", "commits": [record.commit]},
        ]))
        with mock.patch.object(stall_watch, "read_production", side_effect=AssertionError("loaded a destination")):
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertIsNone(self.checkpoint_records()[0].reported)

    def test_checkpoint_follows_the_move_journal_before_git(self) -> None:
        record = self.open_checkpoint()
        before = record.repository
        after = self.root / "moved-checkout"
        source = worktree_records.FolderIdentity.read(before)
        _ = before.rename(after)
        move = worktree_records.WorktreeMove(before, after, "fixture", "unit-one", "unit-one",
                                             worktree_records.MoveOutput.LIVE_UNIT)
        journal = worktree_records.MoveJournal(move, source, worktree_records.FolderIdentity.read(after), "",
                                               before / ".git", (), worktree_records.MoveStage.RELOCATED)
        with mock.patch.object(worktree_records, "move_folder", return_value=self.root / "moves"):
            worktree_records.write_move(journal)
            self.checkpoint_main(after, record.commit)
            for at in (START, START + 60):
                result = self.tick(at)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.checkpoint_records(), [])
        self.assertEqual(self.sent(), [])

    def test_checkpoint_skips_fetch_while_the_merge_line_carries_it(self) -> None:
        record = self.open_checkpoint()
        line = Path(self.environment["GATE_STATE_DIR"]) / "land_queue.json"
        _ = line.write_text(json.dumps([{"destination": "showrunner", "commits": [record.commit]}]))
        self.assertEqual(self.tick(START).returncode, 0)
        with mock.patch.object(stranded_checkpoints, "refresh_main", side_effect=AssertionError("fetched main")):
            result = self.tick(START + 60)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.checkpoint_records()), 1)
        self.checkpoint_main(record.repository, record.commit)
        _ = line.write_text("[]")
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.checkpoint_records(), [])


if __name__ == "__main__":
    _ = unittest.main()
