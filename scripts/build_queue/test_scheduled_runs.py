"""Check Scheduled runs with private systemd and journal records."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, override
from unittest import mock

from scripts.build_queue import scheduled_runs
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate, the_list
from scripts.production.staff_test_support import fixture_member, isolated_staff_file

READ_AT = datetime(2026, 12, 7, 20, tzinfo=UTC)
NIGHTLY = "claude-nightly"
SYNC = "claude-sync"
BATCH = "producer-batch-fixture"
STARTED = "7d4958e842da4a758f6c1cdc7b36dcc5"
SUCCEEDED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"


def journal_run(service: str, invocation: int, start: datetime, *, failed: bool = False,
                seconds: int = 300) -> list[dict[str, str]]:
    end = start + timedelta(seconds=seconds)
    identity = f"{invocation:032x}"
    unit = f"{service}.service"
    common = {"USER_UNIT": unit, "USER_INVOCATION_ID": identity}
    return [
        {**common, "MESSAGE_ID": STARTED, "MESSAGE": f"Starting {service}...",
         "__REALTIME_TIMESTAMP": str(int(start.timestamp() * 1_000_000))},
        {"_SYSTEMD_USER_UNIT": unit, "_SYSTEMD_INVOCATION_ID": identity,
         "MESSAGE": f"--- production/test_fixture_{invocation}.py exit={int(failed)} ---",
         "__REALTIME_TIMESTAMP": str(int((start.timestamp() + 1) * 1_000_000))},
        {**common, "MESSAGE_ID": FAILED if failed else SUCCEEDED, "JOB_RESULT": "failed" if failed else "done",
         "MESSAGE": f"Finished {service}.",
         "__REALTIME_TIMESTAMP": str(int(end.timestamp() * 1_000_000))},
    ]


class TimerFixture:
    def __init__(self, timers: tuple[str, ...] = (NIGHTLY, SYNC, BATCH)) -> None:
        self.timers: tuple[str, ...] = timers
        self.next_run: datetime = READ_AT + timedelta(hours=1)
        self.journal: list[dict[str, str]] = []
        self.commands: list[tuple[str, ...]] = []

    def run(self, command: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(tuple(command))
        timestamp = int(self.next_run.timestamp() * 1_000_000)
        if command[0] == "systemctl" and "list-timers" in command:
            output = json.dumps([
                {"unit": f"{timer}.timer", "activates": f"{timer}.service", "next": timestamp, "last": 0}
                for timer in self.timers
            ])
        elif command[0] == "systemctl" and "show" in command:
            output = "\n\n".join(
                f"Id={timer}.timer\nUnit={timer}.service\nNextElapseUSecRealtime=@{timestamp // 1_000_000}\n"
                + ("TimersCalendar={ OnCalendar=*-*-* 03:00:00 America/New_York ; next_elapse="
                   + f"@{timestamp // 1_000_000} }}\n" if timer == NIGHTLY else
                   "TimersMonotonic={ OnUnitInactiveUSec=15min ; next_elapse=1h }\n")
                for timer in self.timers if f"{timer}.timer" in command
            )
        elif command[0] == "journalctl":
            since = int(command[command.index("--since") + 1].removeprefix("@")) * 1_000_000
            ordered = sorted(self.journal, key=lambda row: int(row["__REALTIME_TIMESTAMP"]))
            output = "\n".join(json.dumps(row) for row in ordered if int(row["__REALTIME_TIMESTAMP"]) >= since)
        else:
            raise AssertionError(f"Unexpected timer command {command}")
        return subprocess.CompletedProcess(command, 0, output, "")


class ScheduledRunsTests(unittest.TestCase):
    output: Path = Path()
    state: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.output = root / "page"
        self.output.mkdir()
        self.state = root / "gate"
        config = root / "config"
        _ = write_config_fixture(config / "the_list.conf")
        _ = self.enterContext(isolated_staff_file(root / "staff.json", {"CONF_DIR": str(config)}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.state), "USER_ZONE": "America/New_York",
        })))

    def test_refresh_keeps_one_row_per_timer_and_marks_finished_runs_in_the_seven_day_window(self) -> None:
        timers = TimerFixture()
        for service, invocation, age, failed in (
            (NIGHTLY, 1, timedelta(hours=3), True),
            (NIGHTLY, 2, timedelta(days=2), False),
            (NIGHTLY, 3, timedelta(days=8), True),
            (SYNC, 4, timedelta(hours=2), False),
            (BATCH, 5, timedelta(hours=1), True),
            ("unrelated-service", 6, timedelta(hours=1), False),
        ):
            timers.journal.extend(journal_run(service, invocation, READ_AT - age, failed=failed))
        timers.journal.extend(journal_run(NIGHTLY, 9, READ_AT - timedelta(minutes=1))[:-1])
        with mock.patch.object(subprocess, "run", side_effect=timers.run):
            report = scheduled_runs.ScheduledRuns().refresh(self.output, READ_AT)

        self.assertEqual(report["read_at"], READ_AT.timestamp())
        self.assertEqual(report["zone"], "America/New_York")
        self.assertEqual(len(report["jobs"]), 2)
        jobs = {job["timer"]: job for job in report["jobs"]}
        self.assertEqual(set(jobs), {f"{NIGHTLY}.timer", f"{SYNC}.timer"})
        nightly = jobs[f"{NIGHTLY}.timer"]
        self.assertEqual([(run["start"], run["status"]) for run in nightly["runs"]], [
            ((READ_AT - timedelta(hours=3)).timestamp(), "failed"),
            ((READ_AT - timedelta(days=2)).timestamp(), "passed"),
        ])
        self.assertEqual([run["status"] for run in jobs[f"{SYNC}.timer"]["runs"]], ["passed"])
        self.assertEqual(nightly["next_run"], timers.next_run.timestamp())
        for text in ("03:00", "natedev"):
            self.assertIn(text, nightly["schedule"])
        self.assertRegex(nightly["schedule"], r"(?i)(daily|every day|mon.*sun)")
        self.assertTrue(nightly["description"])
        self.assertEqual(sum("list-timers" in command for command in timers.commands), 1)
        self.assertEqual(sum("show" in command for command in timers.commands), 1)

    def test_refresh_keeps_a_running_invocation_and_reads_only_new_journal_records(self) -> None:
        timers = TimerFixture((SYNC,))
        start = READ_AT - timedelta(minutes=2)
        entries = journal_run(SYNC, 13, start)
        timers.journal.extend(entries[:-1])
        reader = scheduled_runs.ScheduledRuns()
        later = READ_AT + timedelta(minutes=5)
        with mock.patch.object(subprocess, "run", side_effect=timers.run):
            before = reader.refresh(self.output, READ_AT)
            timers.journal.append(entries[-1])
            after = reader.refresh(self.output, later)

        job_before, = before["jobs"]
        job_after, = after["jobs"]
        self.assertEqual(job_before["runs"], [])
        mark, = job_after["runs"]
        self.assertEqual((mark["start"], mark["end"], mark["status"]),
                         (start.timestamp(), (start + timedelta(minutes=5)).timestamp(), "passed"))
        history_reads = [command for command in timers.commands if command[0] == "journalctl"]
        self.assertEqual(len(history_reads), 2)
        first, second = (int(command[command.index("--since") + 1].removeprefix("@"))
                         for command in history_reads)
        self.assertEqual(first, (READ_AT - timedelta(days=7)).timestamp())
        self.assertLessEqual(READ_AT.timestamp() - 5, second)
        self.assertLessEqual(second, READ_AT.timestamp())

    def test_report_metadata_does_not_contain_the_journal_output(self) -> None:
        timers = TimerFixture((NIGHTLY,))
        lines = journal_run(NIGHTLY, 7, READ_AT - timedelta(hours=1), failed=True)
        private = "Private service output"
        timers.journal.extend([*lines, {**lines[1], "MESSAGE": private}])
        public = "--- production/test_fixture_7.py exit=1 ---"
        with mock.patch.object(subprocess, "run", side_effect=timers.run):
            report = scheduled_runs.ScheduledRuns().refresh(self.output, READ_AT)

        self.assertNotIn(public, json.dumps(report))
        job, = report["jobs"]
        run, = job["runs"]
        path = self.output / "scheduled-runs" / f'{run["id"]}.json'
        log = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        self.assertIn(public, json.dumps(log["lines"]))
        self.assertNotIn(private, json.dumps(log["lines"]))
        self.assertIsNone(log["assigned_at"])
        self.assertIsNone(log["fixed_at"])

    def test_failed_nightly_uses_the_assignment_and_the_exact_list_result_close_time(self) -> None:
        timers = TimerFixture((NIGHTLY,))
        start = READ_AT - timedelta(hours=3)
        finished = start + timedelta(minutes=4)
        assigned = finished + timedelta(minutes=8)
        fixed = assigned + timedelta(minutes=35)
        timers.journal.extend(journal_run(NIGHTLY, 11, start, failed=True))
        other_run_started = start - timedelta(days=1)
        timers.journal.extend(journal_run(NIGHTLY, 12, other_run_started, failed=True))
        result_id = "a" * 24
        other_result_id = "b" * 24
        owner = fixture_member("showrunner", name="builds")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(self.state.parent / "config/console.conf", f"page.list.owner={keeper.id}\n")
        _ = self.enterContext(accepting_console_text())
        unit = fixture_member("unit", name="verify", parent=owner.id)
        directory = self.state / "nightly-red"
        directory.mkdir(parents=True)
        gate.save_nightly_red(directory, gate.NightlyRedResult(
            result_id, "main", "fixture-tree", finished.isoformat(), (), "failed", "passed",
            assignment=gate.NightlyFixAssigned(str(unit.id), assigned.isoformat())))
        gate.save_nightly_red(directory, gate.NightlyRedResult(
            other_result_id, "main", "older-tree", (other_run_started + timedelta(minutes=4)).isoformat(),
            (), "failed", "passed"))

        with (mock.patch.object(the_list, "now", return_value=assigned),
              mock.patch.object(the_list, "_send_assignment_notice")):
            linked = the_list.add(keeper.id, "Fix the nightly check", owner=unit.id, source="fixture",
                                  changes={"evidence": f"Nightly result {result_id}."})
            similar = the_list.add(keeper.id, "Fix another check", owner=unit.id, source="fixture",
                                   changes={"evidence": f"Nightly result {other_result_id}c."})
        with mock.patch.object(the_list, "now", return_value=fixed):
            _ = the_list.close(keeper.id, linked.id, "Fixed the type error.", source="fixture")
        with mock.patch.object(the_list, "now", return_value=fixed + timedelta(minutes=1)):
            _ = the_list.close(keeper.id, similar.id, "Fixed a different error.", source="fixture")

        with mock.patch.object(subprocess, "run", side_effect=timers.run):
            report = scheduled_runs.ScheduledRuns().refresh(self.output, READ_AT)

        job, = report["jobs"]
        new, old = job["runs"]
        logs = [
            cast(dict[str, object], json.loads(
                (self.output / "scheduled-runs" / f'{run["id"]}.json').read_text(encoding="utf-8")))
            for run in (new, old)
        ]
        self.assertEqual((logs[0]["assigned_unit"], logs[0]["assigned_at"], logs[0]["fixed_at"]),
                         ("builds/verify", assigned.timestamp(), fixed.timestamp()))
        self.assertIsNone(logs[1]["assigned_at"])
        self.assertIsNone(logs[1]["fixed_at"])

    def test_a_timer_without_page_text_reports_the_missing_entry(self) -> None:
        unknown = "fixture-no-page-text"
        timers = TimerFixture((unknown,))
        with (mock.patch.object(subprocess, "run", side_effect=timers.run),
              self.assertRaisesRegex(ValueError, rf"{unknown}\.timer")):
            _ = scheduled_runs.ScheduledRuns().refresh(self.output, READ_AT)
